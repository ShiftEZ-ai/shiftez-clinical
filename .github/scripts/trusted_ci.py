"""Protected planner/runner; candidate code supplies test outcomes, never policy code."""
import argparse
import contextlib
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import runpy
import secrets
import statistics
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[2] / "ci")]
import hosted_ci as hosted
import working_policy as policy
import canary_evidence as canaries
import hardening
import impact_coverage
import make_known_failures as maker
from quarantine_registry import (ALLOWANCE_DATE_ENV, QUARANTINE, QUARANTINE_RETIRED, SAFE_NODE,
                                 canonical_node, decode_registry, utc_today)

TRUSTED = Path(__file__).resolve().parents[2]
PR_BROWSER_SMOKE = "tests/test_browser_schedule_smoke.py"
PR_SMOKE = {"tests/test_domain.py", "tests/test_migration_ids.py", PR_BROWSER_SMOKE,
            "tests/test_legacy_prefix_guard.py"}
PR_UNIT_ONLY = {"reason": "pr-unit-only"}
MAIN_BROWSER_SWEEP = {"reason": "main-browser-sweep"}
MAIN_BROWSER_SWEEP_SHARDS = 36
MAIN_BROWSER_SWEEP_WORKFLOW = ".github/workflows/main-browser-sweep.yml"
UNRELATED_BASE = "the PR base is not an ancestor of the main commit running the selector"
# Shard weights only balance shards, and plans and verdicts read main's copy, so a PR changing them runs the
# tests that can read them (pr_unit_selection) rather than the full inventory.
SHARD_WEIGHTS = "ci/hosted-durations.json"
# No CI step installs this lock. Its content reaches tests only through code that reads every lock file: the
# dependency snapshot helper (a CI helper, see pipeline_readers) and the source identity readers.
TOOL_LOCK = "requirements/audit-tool.lock"
LOCK_GLOB = r"""glob\(['"]\*\.lock['"]\)|requirements/\*\.lock"""
PR_UNIT_TARGET_SECONDS = 60
PR_UNIT_HEAVY_SECONDS = 280
PR_UNIT_NODE_BUCKETS = 2
BUCKET_COLLECTION_SUFFIX = ".bucket-collection.json"
AFFECTED_UNIT_OUTPUT_LIMIT = 48 * 1024
PR_HARD_LIMIT_TESTS = (
    ("clinical safety",
     ("packages/domain/", "packages/contracts/rule_catalogue.py", "packages/contracts/schemas.py",
      "apps/worker/", "apps/api/services/rule", "apps/api/services/bulk_rule",
      "apps/api/services/planning", "apps/api/services/generation", "apps/api/commands.py"),
     {"tests/test_mandatory_safety_rules.py", "tests/test_cp_sat_generation.py", "tests/test_golden_scenarios.py"}),
    ("organisation isolation", ("apps/api/", "packages/contracts/tenancy.py"),
     {"tests/test_organisation_isolation.py"}),
    ("data safety", ("migrations/", "packages/contracts/audit.py", "apps/api/services/audit_log.py",
      "apps/api/models.py", "apps/api/db.py",
      "apps/api/services/leaver", "apps/api/commands.py"),
     {"tests/test_data_safety.py", "tests/test_migration_ids.py"}),
)
SHARD_INVENTORY_GUARD = "tests/test_shard_features.py"
TEST_SOURCE_GUARDS = {"tests/test_clock_guard.py", "tests/test_cpu_budget.py", "tests/test_timing_guard.py",
                      SHARD_INVENTORY_GUARD}
QUARANTINE_GUARDS = {
    "tests/test_hosted_ci.py", "tests/test_known_failures.py", "tests/test_policy_importer_v32.py",
    "tests/test_policy_v33.py", "tests/test_policy_v34.py", "tests/test_postgres_markers.py",
    "tests/test_quarantine_validity.py", "tests/test_queue_reuse.py", "tests/test_retry_quarantine.py",
    "tests/test_stop_loss.py", "tests/test_timing_guard.py", "tests/test_two_observation_gate.py",
    "tests/test_working_policy.py",
}
TOP_LEVEL_TEST = policy.re.compile(r"tests/test_[\w-]+\.py")


def settings(*, plan=None):
    data = policy.decode((TRUSTED / "ci/bootstrap-settings.json").read_bytes())
    group_shards = data.pop("merge_group_shards", None)
    if (set(data) != {"schema", "unit_shards", "browser_shards", "unit_workers", "browser_workers",
                     "unstable_limit", "unstable_issue", "unstable_expires_on", "cleanup_issue"} or data["schema"] != 1
            or any(type(data[k]) is not int or data[k] < 1 for k in ("unit_shards", "browser_shards", "unstable_limit"))
            or any(type(data[k]) is not int or not 1 <= data[k] <= 8 for k in ("unit_workers", "browser_workers"))):
        raise ValueError("Protected bootstrap configuration is invalid")
    if group_shards is not None:
        if (not isinstance(group_shards, dict) or set(group_shards) != {"unit_shards", "browser_shards"}
                or any(type(n) is not int or n < 1 for n in group_shards.values())):
            raise ValueError("Protected merge-group shard counts are invalid")
        event = os.getenv("GITHUB_EVENT_NAME")
        if event == "merge_group" or (event == "pull_request" and plan is not None):
            data.update(group_shards)
    return data


def pinned_root():
    data = policy.decode((TRUSTED / "ci/approved-root.json").read_bytes())
    if data["repository_id"] != policy.REPOSITORY or data["approval"] != "APPROVED":
        raise ValueError("Approved root has not been confirmed by Delivery")
    policy.commit(data["sha"])
    policy.commit(data["tree"])
    return data


def output(values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as destination:
        for key, value in values.items():
            destination.write(key + "=" + str(value) + "\n")


def default_branch_pr(data, kind):
    return kind == "pull_request" and data["pull_request"]["base"]["ref"] == policy.default_branch(data)


def main_browser_sweep(data, kind):
    """A default-branch push from the main browser sweep workflow; any other caller keeps the full plan."""
    if kind != "push":
        return False
    default = policy.default_branch(data)
    # A called workflow sees the caller's workflow ref.
    caller = f"{data['repository'].get('full_name')}/{MAIN_BROWSER_SWEEP_WORKFLOW}@refs/heads/{default}"
    return os.environ["GITHUB_REF"] == "refs/heads/" + default and os.getenv("GITHUB_WORKFLOW_REF") == caller


def main_browser_sweep_shards(selected, seconds, count):
    """The sweep runs every browser file as whole files in one wave of duration-balanced shards."""
    if not selected:
        return []
    return hosted.balance(selected, seconds, min(MAIN_BROWSER_SWEEP_SHARDS, count, len(selected)))


def select():
    data = policy.decode(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    kind = os.environ["GITHUB_EVENT_NAME"]
    trusted_sha = subprocess.check_output(["git", "-C", str(TRUSTED), "rev-parse", "HEAD"], text=True).strip()
    measurement = (data.get("inputs") or {}).get("root_measurement", False) in (True, "true")
    if measurement:
        if kind != "workflow_dispatch" or os.environ["GITHUB_REF"] != "refs/heads/" + policy.default_branch(data):
            raise ValueError("Root measurements dispatch only the protected dev workflow")
        candidate = pinned_root()["sha"]
    elif kind == "schedule":
        candidate = policy.commit(trusted_sha)
    elif kind == "pull_request" and os.getenv("TRUSTED_BOOTSTRAP") == "true":
        candidate = policy.commit(data["pull_request"]["head"]["sha"])
    else:
        candidate = policy.commit(os.environ["GITHUB_SHA"])
    config = settings()
    output({"candidate_sha": candidate, "measurement": str(measurement).lower(),
            "trusted_sha": trusted_sha,
            "pr_unit_only": str(default_branch_pr(data, kind) and os.getenv("TRUSTED_BOOTSTRAP") != "true").lower(),
            "browser_sweep": str(main_browser_sweep(data, kind)).lower(),
            "unit_count": config["unit_shards"], "browser_count": config["browser_shards"]})


def pr_changed_files(base, candidate, git):
    diff = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z")
    return {path.decode() for path in policy.paths(git(*diff, base, candidate, "--"))}


def quarantine_revision(branch, default, base, candidate):
    """A release reads the accepted base's quarantine; integration reads the candidate's. main releases only while it is not the default."""
    return base if branch == "main" and default != "main" else candidate


def direct_ownership_unchanged(git, base, trusted_sha):
    return ownership_drift(git, base, trusted_sha) is None


def ownership_drift(git, base, trusted_sha):
    """None when trusted ownership equals the PR base's; otherwise the first reason it may differ."""
    if base == trusted_sha:
        return None
    try:
        git("merge-base", "--is-ancestor", base, trusted_sha)
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        return UNRELATED_BASE
    delta = policy.paths(git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-status", "-z",
                             base, trusted_sha, "--"))
    for status, path in zip(delta[::2], delta[1::2], strict=True):
        name = path.rsplit(b"/", 1)[-1]
        if (status not in {b"A", b"D", b"M", b"T"}
                or policy.protected(path)
                or path.startswith((b"tests/", b"test_support/", b"scripts/", b"tools/", b"requirements/"))
                or name in {b".gitattributes", b"conftest.py", b"package.json", b"pyproject.toml",
                            b"setup.cfg", b"tox.ini", b"pytest.ini", b"pytest.toml"}
                or name.endswith((b".lock", b"-lock.json", b".pth"))
                or (status != b"M" and name.endswith(b".py"))):
            return f"{status.decode()} {path.decode(errors='replace')}"
    # Direct ownership reads test contents and resolves imports against Python module paths.
    return None


def pr_scope(data, git, trusted_sha, base, candidate):
    pr = data["pull_request"]
    branch = pr["base"]["ref"]
    default = policy.default_branch(data)
    if ((branch != default and not policy.release_branch(branch))
            or any(label["name"] == "full-ci" for label in pr["labels"])):
        print("PR test selection: FULL (event target or explicit full selection)")
        return None
    if branch == default and not direct_ownership_unchanged(git, base, trusted_sha):
        print("PR test selection: FULL (protected ownership differs from the verified PR base)")
        return None
    changed = pr_changed_files(base, candidate, git)
    if not changed:
        print("PR test selection: FULL (no verified changed paths)")
        return None
    if any(policy.protected(path.encode()) or path.rsplit("/", 1)[-1] == "generated.ts"
           or path.endswith((".lock", "-lock.json"))
           for path in changed):
        print("PR test selection: FULL (CI configuration, generated configuration or lock input)")
        return None
    if branch != default and any(path.startswith(("migrations/", "packages/contracts/")) for path in changed):
        print("PR test selection: FULL (release ownership for migration or contract inputs is unresolved)")
        return None
    inventory = policy.control_inventory(base)
    for path in sorted(changed):
        before, after = policy.read_file(base, path), policy.read_file(candidate, path)
        tier, reason = policy.tier(path, before, after, inventory)
        if tier == 1 or path.rsplit("/", 1)[-1] == "conftest.py":
            print(f"PR test selection: FULL (test configuration or control: {reason})")
            return None
        if tier == 2 and not (
            path.startswith(("apps/", "packages/")) and path.endswith((".py", ".ts", ".css"))
            or branch == default and (path.startswith("migrations/versions/")
                                      or path.startswith("tests/") and not Path(path).name.startswith("test_"))
            or ordinary_test_module(path, before, after, inventory)
        ):
            print("PR test selection: FULL (ownership of a test or build input is unresolved)")
            return None
    return changed


def ordinary_test_module(path, before, after, inventory):
    """Allow ordinary top-level test modules while keeping Working Policy's tiers."""
    if (after is None or path in inventory["product_imports"]
            or not TOP_LEVEL_TEST.fullmatch(path)):
        return False
    try:
        if "\0" in (before or b"").decode("utf-8") or "\0" in after.decode("utf-8"):
            return False
        return not (policy.python_controls(after) or policy.mechanisms(after) or policy.reporter_controls(after))
    except (SyntaxError, ValueError):
        return False


def pr_required_files(changed, files, *, exact_base=False):
    required = changed & files
    if not exact_base:
        required |= PR_SMOKE
    if any(TOP_LEVEL_TEST.fullmatch(path) for path in changed):
        required |= TEST_SOURCE_GUARDS
    # The inventory reads every unit file and its local helpers, outside the ownership graph.
    elif any(path.startswith("tests/") and path.endswith(".py") for path in changed):
        required.add(SHARD_INVENTORY_GUARD)
    for group, prefixes, tests in PR_HARD_LIMIT_TESTS:
        touched = {area for area in prefixes if any(path.startswith(area) for path in changed)}
        if touched:
            print(f"PR hard-limit coverage: {group} (changed inputs in {', '.join(sorted(touched))})")
            required |= tests
    return required


def affected_files(changed, files, *, exact_base=False, release_base=None):
    if not changed:
        return None
    required = pr_required_files(changed, files, exact_base=exact_base)
    if not required <= files:
        print("PR test selection: FULL (the candidate inventory is missing a required test)")
        return None
    try:
        read_owners = runpy.run_path(str(TRUSTED / "scripts/affected_tests.py"))["direct_test_owners"]
        paths = sorted(changed)
        if release_base is None:
            owners = read_owners(paths, files, direct_only=exact_base)
        else:
            # Use a separate index and worktree so the verified base is read only as data.
            with tempfile.TemporaryDirectory(prefix="ci-ownership-") as scratch:
                root = Path(scratch) / "tree"
                root.mkdir()
                env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / "index"))
                git = ["git", "--work-tree", str(root)]
                subprocess.run([*git, "read-tree", "--no-sparse-checkout", release_base], env=env, check=True)
                subprocess.run([*git, "checkout-index", "--all", "--prefix", str(root) + os.sep],
                               env=env, check=True)
                owners = read_owners(paths, files, root=root)
    except Exception as error:
        print(f"::warning::PR test selection: FULL (selector error: {type(error).__name__})")
        return None
    if not isinstance(owners, set) or not owners <= files:
        print("PR test selection: FULL (missing or invalid test ownership)")
        return None
    return required | owners


def pr_test_controls(changed, base, candidate):
    """The first changed test control as "path (why)", or None."""
    control = pr_test_control(changed, base, candidate)
    return control and f"{control[0]} ({control[1]})"


def pr_test_control(changed, base, candidate):
    """The first changed test control as (path, why), or None."""
    if not changed:
        return None
    inventory = policy.control_inventory(base)
    for path in sorted(changed):
        try:
            before, after = policy.read_file(base, path), policy.read_file(candidate, path)
            if path.startswith("tests/") and after is None:
                return path, "deleted test file"
            tier, reason = policy.tier(path, before, after, inventory)
        except ValueError:
            # Working Policy refuses unreadable controls independently.
            return path, "unreadable"
        if tier == 1:
            return path, reason
    return None


def quarantine_removal_files(base, candidate):
    try:
        raw_before, before = registry_at_revision(base)
        raw_after, after = registry_at_revision(candidate)
        removed = before.keys() - after.keys()
        if not removed or list(after.items()) != [(node, row) for node, row in before.items() if node not in removed]:
            return None

        raw_retired_before, retired_before = policy.retired_at_revision(base, allow_legacy=False)
        raw_retired_after, retired_after = policy.retired_at_revision(candidate, allow_legacy=False)
        if raw_retired_before != raw_retired_after:
            appended = retired_after.keys() - retired_before.keys()
            if (not appended or not appended <= removed
                    or list(retired_after.items())[:len(retired_before)] != list(retired_before.items())):
                return None
            policy.quarantine_retired_change(raw_retired_before, raw_retired_after, raw_before, raw_after)
    except ValueError:
        return None
    return QUARANTINE_GUARDS | {node.partition("::")[0] for node in removed}


def full_cause(rule, paths):
    """One reason a PR runs the full unit inventory, with the relevant changed paths."""
    return {"rule": rule, "paths": sorted(paths)}


def full_unit_causes(changed, scope, labels):
    """Every path-level reason a PR runs the full unit inventory."""
    kinds = {
        "CI control or protected path": lambda path: policy.protected(path.encode()) and path != SHARD_WEIGHTS,
        "lockfile": lambda path: path.endswith((".lock", ".lock.json", "-lock.json")) and path != TOOL_LOCK,
        "generated contracts (generated.ts)": lambda path: Path(path).name == "generated.ts",
        "pytest configuration (conftest.py)": lambda path: Path(path).name == "conftest.py",
    }
    causes = [full_cause("full-ci label", changed)] if any(label["name"] == "full-ci" for label in labels) else []
    if QUARANTINE_RETIRED in changed and QUARANTINE not in changed:
        causes.append(full_cause("quarantine ledger changed without its registry", [QUARANTINE_RETIRED]))
    for kind, matches in kinds.items():
        if paths := [path for path in scope if matches(path)]:
            causes.append(full_cause(kind, paths))
    return causes


def pipeline_readers(candidate, files):
    """Unit tests in the candidate that name a CI helper module: CI helpers read SHARD_WEIGHTS and TOOL_LOCK."""
    helpers = sorted({Path(path).stem for path in policy.git("ls-tree", "-r", "--name-only", candidate,
                                                             ".github/scripts", "ci").decode().splitlines()
                      if path.endswith(".py")})
    try:
        found = policy.git("grep", "-l", "-w", "-E", "|".join(map(re.escape, helpers)), candidate, "--", "tests")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        found = b""
    paths = {line.partition(":")[2] for line in found.decode().splitlines()}
    return {path for path in paths & files if not Path(path).name.startswith("test_browser")}


def lock_test_owners(selector, revision, root, files):
    """Follow imports from the application code that reads the lock glob in the trusted tree."""
    try:
        found = policy.git("grep", "-l", "-E", LOCK_GLOB, revision, "--", "apps", "packages")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        return None
    readers = [line.partition(":")[2] for line in found.decode().splitlines()]
    tests = set()
    for reader in readers:
        owners = selector["owners"](root, [reader], pr=True) & files
        if not owners:
            return None
        tests.update(owners)
    return tests or None


@contextlib.contextmanager
def revision_tree(revision):
    """A verified commit's files as data in a scratch directory, read through Working Policy's git."""
    with tempfile.TemporaryDirectory(prefix="ci-ownership-") as scratch:
        root = Path(scratch) / "tree"
        root.mkdir()
        with tarfile.open(fileobj=io.BytesIO(policy.git("archive", "--format=tar", revision))) as archive:
            archive.extractall(root, filter="data")
        yield root


def unit_scope(changed):
    """Changed paths the unit selector classifies; quarantine files are checked as retirements instead."""
    return changed - {QUARANTINE, QUARANTINE_RETIRED}


def pr_unit_files(changed, files, *, base, candidate, trusted_sha, labels=()):
    return pr_unit_selection(changed, files, base=base, candidate=candidate, trusted_sha=trusted_sha,
                             labels=labels)[0]


def pr_unit_selection(changed, files, *, base, candidate, trusted_sha, labels=()):
    """The PR's unit test files and every reason (full_cause) it runs the full unit inventory instead."""
    scope = unit_scope(changed)
    unit_files = {path for path in files if not Path(path).name.startswith("test_browser")}
    causes = full_unit_causes(changed, scope, labels)
    owners, ownership_base = None, None
    if not causes:
        drift = ownership_drift(policy.git, base, trusted_sha)
        # The plan records the base; the selector commit is in the job's outputs.
        if drift == UNRELATED_BASE:
            causes.append(full_cause(UNRELATED_BASE, changed))
        elif drift is not None:
            # The base is trusted history, so its tests are read as data by the trusted selector.
            print(f"PR unit selection: reading test ownership from PR base {base}; "
                  f"main differs first at {drift}")
            ownership_base = base
    if not causes and (control := pr_test_control(scope - {SHARD_WEIGHTS}, base, candidate)):
        path, why = control
        causes.append(full_cause(f"test configuration or control ({why})", [path]))
    if not causes:
        retirements = quarantine_removal_files(base, candidate) if QUARANTINE in changed else set()
        if retirements is None or not retirements <= files:
            causes.append(full_cause("quarantine removal is not a verified retirement", [QUARANTINE]))
        elif scope:
            selector = runpy.run_path(str(TRUSTED / "scripts/affected_tests.py"))
            options = {"direct_only": True, "optional_unowned": {path for path in scope if path.endswith(".md")}}
            direct_paths = sorted(scope - {TOOL_LOCK})

            def owned(**root):
                def direct(paths):
                    found = selector["direct_test_owners"](paths, files, **root, **options)
                    if found is not None and (not isinstance(found, set) or not found <= files):
                        raise ValueError("Could not verify affected test ownership for the pull request")
                    return found

                found = direct(direct_paths) if direct_paths else set()
                lock_tests = set()
                if found is not None and TOOL_LOCK in scope:
                    lock_tests = lock_test_owners(selector, ownership_base or trusted_sha, root.get("root", TRUSTED),
                                                 files)
                    if lock_tests is None:
                        return None, full_cause("unresolved test ownership of lock readers", [TOOL_LOCK])
                    found = found | lock_tests
                if found is not None and not unit_files <= found:
                    return found, None

                # On a full run, identify the inputs whose ownership forced it from the same trusted tree.
                with contextlib.redirect_stdout(io.StringIO()):
                    by_path = {path: direct([path]) for path in direct_paths}
                if found is None:
                    unresolved = [path for path, tests in by_path.items() if tests is None]
                    return None, full_cause("unresolved direct test ownership", unresolved or direct_paths)
                if TOOL_LOCK in scope:
                    by_path[TOOL_LOCK] = lock_tests
                full_paths = [path for path, tests in by_path.items() if tests is not None and unit_files <= tests]
                if full_paths:
                    return found, full_cause("owners of a changed path include every unit file", full_paths)
                contributors = [path for path, tests in by_path.items() if tests is not None and tests & unit_files]
                return found, full_cause("owners of changed paths include every unit file", contributors or scope)

            cause = None
            if ownership_base is None:
                owners, cause = owned()
            else:
                try:
                    with revision_tree(ownership_base) as root:
                        owners, cause = owned(root=root)
                except (OSError, tarfile.TarError, subprocess.CalledProcessError) as error:
                    cause = full_cause(f"PR base tree unreadable ({type(error).__name__})", scope)
            if cause is not None:
                causes.append(cause)
        else:
            owners = set()
        if owners is not None:
            owners = owners | retirements
            if scope & {SHARD_WEIGHTS, TOOL_LOCK}:
                owners |= pipeline_readers(candidate, files)
    required = pr_required_files(changed, files) | (files if owners is None else owners)
    unit = {path for path in required if not Path(path).name.startswith("test_browser")}
    if not unit or not unit <= files:
        raise ValueError("Pull request unit selection is missing required test files")
    if not causes and unit == unit_files:
        causes.append(full_cause("selected and required tests cover every unit file", changed))
    for cause in causes:
        print(f"PR unit selection: FULL ({cause['rule']}{': ' if cause['paths'] else ''}{', '.join(cause['paths'])})")
    if owners is None:
        print("PR unit selection: full inventory (explicit selection, shared input or unresolved ownership)")
    return unit, causes


def test_inventory():
    files = sorted(p for p in hosted.git("ls-files", "tests").splitlines()
                   if policy.re.fullmatch(r"tests/(?:[\w-]+/)*test_[\w-]+\.py", p))
    if not files or any(Path(p).is_symlink() or not Path(p).is_file() for p in files):
        raise ValueError("Invalid candidate file inventory")
    return files


def nightly_selection():
    rows = policy.decode((TRUSTED / "ci/nightly-selection.json").read_bytes())
    if not isinstance(rows, dict):
        raise ValueError("Nightly selection must map test files to node lists and durations")
    for path, row in rows.items():
        if not isinstance(row, dict) or set(row) != {"queue_seconds", "nodes"}:
            raise ValueError("Invalid nightly selection for " + path)
        weight = row["queue_seconds"]
        if type(weight) not in {int, float} or not 0 <= weight < float("inf"):
            raise ValueError("Invalid nightly duration for " + path)
        if (not isinstance(row["nodes"], list) or not row["nodes"]
                or any(not isinstance(node, str) or not SAFE_NODE.fullmatch(node)
                       or node.partition("::")[0] != path or node == hosted.TIMING_NODE for node in row["nodes"])
                or row["nodes"] != sorted(set(row["nodes"]))):
            raise ValueError("Invalid nightly selection for " + path)
    return rows


def verify_nightly_selection(plan, *, merge_group):
    expected = sorted(node for row in nightly_selection().values() for node in row["nodes"]) if merge_group else []
    if plan.get("nightly_nodes", []) != expected:
        raise ValueError("Plan nightly selection differs from protected policy")
    return set(expected)


def duration_shards(selected, seconds, count, smaller_count, *, workers=1, target_seconds=120):
    if type(workers) is not int or workers < 1:
        raise ValueError("Worker count must be a positive integer")
    if type(target_seconds) is not int or target_seconds < 1:
        raise ValueError("Shard target seconds must be a positive integer")
    if not selected:
        return []
    median = statistics.median(seconds.values())
    total = sum(seconds.get(path, median) for path in selected)
    # The duration map sums test case seconds across workers.
    count = min(count, len(selected), max(1, math.ceil(total / (target_seconds * workers))))
    shards = hosted.balance(selected, seconds, count)
    if count > smaller_count:
        # Extra runners only help when they shorten the longest planned shard.
        smaller = hosted.balance(selected, seconds, smaller_count)
        if max(row["expected_seconds"] for row in smaller) <= max(row["expected_seconds"] for row in shards):
            return smaller
    return shards


def pr_unit_shards(selected, seconds, count, smaller_count, *, workers):
    shards = duration_shards(selected, seconds, count, smaller_count, workers=workers,
                             target_seconds=PR_UNIT_TARGET_SECONDS)
    if not shards or len(shards) == count:
        return shards
    median = statistics.median(seconds.values())
    weights = {file: seconds.get(file, median) for file in selected}
    ordered = sorted(selected, key=lambda file: (-weights[file], file))
    available = min(count - len(shards), count // PR_UNIT_NODE_BUCKETS)
    heavy = [file for file in ordered if weights[file] > PR_UNIT_HEAVY_SECONDS][:available]
    if not heavy:
        return shards

    # Reserve distinct shards for the buckets, then place whole files around them.
    buckets = [{"files": [file], "expected_seconds": weights[file] / PR_UNIT_NODE_BUCKETS,
                "node_bucket": {"file": file, "bucket": index, "buckets": PR_UNIT_NODE_BUCKETS}}
               for file in heavy for index in range(PR_UNIT_NODE_BUCKETS)]
    buckets.extend({"files": [], "expected_seconds": 0.0} for _ in range(len(shards) + len(heavy) - len(buckets)))
    for file in ordered:
        if file not in heavy:
            shard = min(buckets, key=lambda row: (row["expected_seconds"], len(row["files"])))
            shard["files"].append(file)
            shard["expected_seconds"] += weights[file]
    for shard in buckets:
        shard["files"].sort()
        shard["expected_seconds"] = round(shard["expected_seconds"], 3)
    return buckets


def plan(base, measurement, *, pr_unit_only=False):
    candidate = hosted.git("rev-parse", "HEAD")
    candidate_tree = hosted.git("rev-parse", "HEAD^{tree}")
    event = None
    if (not measurement and os.getenv("GITHUB_EVENT_NAME") == "pull_request"
            and os.getenv("TRUSTED_BOOTSTRAP") != "true"):
        event = policy.event()
        merge_base = policy.pr_test_base(event, candidate)
        branch = event["pull_request"]["base"]["ref"]
        default = policy.default_branch(event)
        if branch == default or policy.release_branch(branch):
            base = merge_base
    if measurement:
        root = pinned_root()
        if (candidate, candidate_tree) != (root["sha"], root["tree"]):
            raise ValueError("Root measurement tree changed")
        replicas = [1]
    else:
        # Existing reader decides replica count from Git objects; no candidate Python import.
        context = maker.context(base)
        replicas = context["replicas"]
    durations = TRUSTED / "ci/hosted-durations.json"
    data = hosted.load_durations(durations)
    files = test_inventory()
    result = {"schema": 1, "sha": candidate, "tree": candidate_tree, "base_sha": base,
              "replicas": replicas, "smoke": False, "inventory_sha256": hosted.digest(files),
              "duration_sha256": canaries.sha(durations), "suites": {}}
    if ALLOWANCE_DATE_ENV in os.environ:
        result["allowance_date"] = utc_today().isoformat()
    selected_files = None
    sweep = (not measurement and os.getenv("GITHUB_EVENT_NAME") == "push"
             and main_browser_sweep(policy.event(), "push"))
    if pr_unit_only:
        if event is None or not default_branch_pr(event, "pull_request") or replicas != [1]:
            raise ValueError("Unit-only planning requires a qualified default-branch pull request")
        trusted_sha = subprocess.check_output(["git", "-C", str(TRUSTED), "rev-parse", "HEAD"], text=True).strip()
        changed = pr_changed_files(base, candidate, policy.git)
        selected_files, result["full_unit_causes"] = pr_unit_selection(
            changed, set(files), base=base, candidate=candidate, trusted_sha=trusted_sha,
            labels=event["pull_request"]["labels"])
    elif sweep:
        selected_files = {path for path in files if Path(path).name.startswith("test_browser")}
    elif event is not None and not context["bootstrap"]:
        trusted_sha = subprocess.check_output(["git", "-C", str(TRUSTED), "rev-parse", "HEAD"], text=True).strip()
        try:
            changed = pr_scope(event, policy.git, trusted_sha, base, candidate)
        except Exception as error:
            print(f"::warning::PR test selection: FULL (scope reader error: {type(error).__name__})")
            changed = None
        if changed is not None:
            release_base = base if branch != default else None
            selected_files = affected_files(changed, set(files), exact_base=branch == default,
                                            release_base=release_base)
        if selected_files is not None:
            print(f"PR test selection: {len(selected_files)} of {len(files)} test files")
    if selected_files is not None:
        result["selection"] = (PR_UNIT_ONLY if pr_unit_only else MAIN_BROWSER_SWEEP if sweep
                               else {"reason": "affected"})
        files = sorted(selected_files)
    nightly = nightly_selection() if os.getenv("GITHUB_EVENT_NAME") == "merge_group" and not measurement else {}
    if nightly:
        if nightly.keys() - set(files):
            raise ValueError("Nightly selection references files outside the candidate inventory. "
                             "Remove the selection entries from main before renaming or removing the tests.")
        result["nightly_nodes"] = sorted(node for row in nightly.values() for node in row["nodes"])
    config = settings(plan=None if measurement else result)
    pr_defaults = settings() if selected_files is not None else config
    for suite in ("unit", "browser"):
        selected = [p for p in files if Path(p).name.startswith("test_browser") == (suite == "browser")]
        seconds = data["suites"][suite]["files"]
        if nightly:
            seconds = seconds | {p: nightly[p]["queue_seconds"] for p in selected if p in nightly}
        count = config[suite + "_shards"]
        if pr_unit_only and suite == "browser":
            shards = []
        elif pr_unit_only:
            shards = pr_unit_shards(selected, seconds, count, pr_defaults["unit_shards"], workers=config["unit_workers"])
        elif sweep:
            shards = main_browser_sweep_shards(selected, seconds, count)
        elif selected_files is not None:
            shards = duration_shards(selected, seconds, count, pr_defaults[suite + "_shards"])
        else:
            shards = hosted.balance(selected, seconds, count)
        result["suites"][suite] = {"shards": shards,
                                  "median_files": sorted(set(selected) - seconds.keys())}
    return result


def require_plan_allowance_date(plan):
    # Older workflow revisions produced sealed plans without a date.
    if "allowance_date" in plan and (ALLOWANCE_DATE_ENV not in os.environ
                                     or plan["allowance_date"] != utc_today().isoformat()):
        raise ValueError("Plan allowance date differs from Checks")


def runner_plan(base, measurement, suite, shard, seal, *, pr_unit_only=False):
    path = os.getenv("CI_CHECKS_PLAN")
    # The first unit shard independently checks the entire plan on every PR, except a sealed unit-only plan:
    # ci-gate re-derives that selection and its shards from trusted code and refuses any difference.
    if (not path or measurement or os.getenv("GITHUB_EVENT_NAME") != "pull_request"
            or os.getenv("TRUSTED_BOOTSTRAP") == "true" or (suite == "unit" and shard == 1 and not pr_unit_only)):
        return plan(base, measurement, pr_unit_only=pr_unit_only)
    event = policy.event()
    branch = event["pull_request"]["base"]["ref"]
    # Legacy promotion plans may use the integration branch as their baseline.
    if branch != policy.default_branch(event) and not policy.release_branch(branch):
        return plan(base, measurement, pr_unit_only=pr_unit_only)
    candidate = policy.decode(Path(path).read_bytes())
    if hosted.digest(candidate) != seal:
        raise ValueError("Runner plan identity differs from the trusted plan")
    require_plan_allowance_date(candidate)
    sha, tree = hosted.git("rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    if (candidate["sha"], candidate["tree"], candidate["base_sha"]) != (sha, tree, base):
        raise ValueError("Checks plan differs from the shard candidate or base")
    if candidate["base_sha"] != policy.pr_test_base(event, sha):
        raise ValueError("Checks plan differs from the verified target parent")
    if candidate["inventory_sha256"] != hosted.digest(test_inventory()):
        raise ValueError("Checks plan differs from the shard test inventory")
    if suite == "unit" and shard == 1 and candidate.get("selection") != PR_UNIT_ONLY:
        return plan(base, measurement, pr_unit_only=pr_unit_only)
    print("Using the sealed Checks plan")
    return candidate


def census_files(plan, files):
    if "selection" in plan:
        scope = {path for row in plan["suites"].values() for shard in row["shards"] for path in shard["files"]}
        return set(files) & scope
    return set(files)


def nightly_deselections(collected, nodes, sentinels):
    product = [node for node in collected if not any(token in node for token in sentinels)]
    deferred = {node for node in product if canonical_node(node) in nodes}
    if {canonical_node(node) for node in deferred} != nodes:
        raise ValueError("Nightly selection references nodes absent from the candidate collection. "
                         "Remove the selection entries from main before renaming or removing the tests.")
    if not set(product) - deferred:
        raise ValueError("Nightly selection emptied a merge-group shard")
    return deferred


def partition_nodes(nodes, bucket_count):
    groups = {}
    for node in nodes:
        name, bracket, parameter = node.split("::", 1)[1].partition("[")
        key = parameter.removesuffix("]") if bracket else name.rsplit("::", 1)[-1]
        groups.setdefault(key, set()).add(node)
    if sum(map(len, groups.values())) != len(nodes):
        raise ValueError("Duplicate nodes in bucket collection")

    buckets = [set() for _ in range(bucket_count)]
    for key in sorted(groups, key=lambda key: (-len(groups[key]), key)):
        min(buckets, key=len).update(groups[key])
    return buckets


def pytest_configure(config):
    """Match the bucket's trailing --deselect values as exact node IDs."""
    count = int(os.environ["TRUSTED_BUCKET_DESELECTION_COUNT"])
    deselect = config.getoption("deselect")
    excluded = set(deselect[-count:])
    config.option.deselect = deselect[:-count]

    class ExactDeselection:
        def pytest_collection_modifyitems(self, items):
            deselected = [item for item in items if item.nodeid in excluded]
            items[:] = [item for item in items if item.nodeid not in excluded]
            config.hook.pytest_deselected(items=deselected)

    config.pluginmanager.register(ExactDeselection())


def invocation(targets, suite, report, extra, workers, base_targets=None, *, partial=False, nightly_nodes=(),
               node_bucket=None):
    """Keep raw deliberate FAIL/ERROR; normalization removes only verified random sentinels."""
    flags=hardening.load()
    config_file = Path.cwd() / "pyproject.toml"
    if config_file.is_symlink() or not config_file.is_file():
        raise ValueError("Candidate pytest configuration is missing or linked")
    # An outside sentinel changes pytest config discovery even with --rootdir; bind it explicitly.
    with tempfile.TemporaryDirectory(prefix="ci-canary-", dir=os.environ["RUNNER_TEMP"]) as scratch:
        folder = Path(scratch)
        manifest = {kind: "test_" + secrets.token_hex(20) for kind in ("passed", "failed", "skipped", "error")} if flags['canaries'] else {}
        if flags['canaries']:
            functions = folder / ("test_" + secrets.token_hex(20) + ".py")
            error = folder / (manifest["error"] + ".py")
            marker = "pytestmark = pytest.mark.browser\n" if suite == "browser" else ""
            timing = targets == [hosted.TIMING_NODE]
            timeout_setup = "from threading import Event\n" if timing else ""
            timeout_marker = "@pytest.mark.timeout(1)\n" if timing else ""
            failure = "    Event().wait(5)\n" if timing else "    assert False\n"
            functions.write_text("import pytest\n" + marker + timeout_setup
                + "def " + manifest["passed"] + "():\n    assert True\n"
                + timeout_marker + "def " + manifest["failed"] + "():\n" + failure
                + "def " + manifest["skipped"] + "():\n    pytest.skip('trusted sentinel')\n", encoding="utf-8")
            error.write_text("raise RuntimeError('trusted collection sentinel')\n", encoding="utf-8")
        raw = report.with_suffix(".raw.xml")
        census = report.with_suffix(".collection.json")
        deselected = report.with_suffix(".deselected.json")
        collection_raw = report.with_suffix(".collection.xml")
        def pytest_command(project, selected, options):
            return [sys.executable,"-m","pytest","-p","hosted_ci","-p","sentinel_plugin","-q",
                    *selected,*([str(folder)] if flags['canaries'] else []),"-m",hosted.execution_marker(suite),"-c",str(project/"pyproject.toml"),
                    "--rootdir="+str(project),"--continue-on-collection-errors",
                    "--timeout=600","--timeout-method=signal","-o","faulthandler_timeout=540",*options]
        def collection_ok(code,cases):
            if not flags['canaries']:return code in ((0, 5) if partial else (0,)) and not cases
            return code in (1,2) and bool(cases) and all(manifest['error'] in canaries.node(c) and canaries.outcome(c)=='error' for c in cases)
        command=pytest_command(Path.cwd(),targets,extra)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(__file__).resolve().parent), str(Path.cwd())]),
               "TRUSTED_COLLECTION_OUTPUT": str(census.resolve())}
        env.pop("PYTEST_ADDOPTS", None)
        env.pop("PYTEST_PLUGINS", None)
        if flags['node_census'] and base_targets is not None:
            base_dir=Path(os.environ["CENSUS_BASE_DIR"]).resolve()
            base_raw=report.with_suffix(".base.collection.xml")
            base_census=report.with_suffix(".base.collection.json")
            base_env={**env,"PYTHONPATH":os.pathsep.join([str(Path(__file__).resolve().parent),str(base_dir)]),
                      "TRUSTED_COLLECTION_OUTPUT":str(base_census.resolve())}
            base_nodes = []
            if base_targets:
                base_code=subprocess.call([*pytest_command(base_dir,base_targets,[]),"-n","0","--collect-only","--junitxml="+str(base_raw.resolve())],cwd=base_dir,env=base_env)
                base_cases=list(ET.parse(base_raw).getroot().iter("testcase"))
                if not collection_ok(base_code,base_cases):
                    raise ValueError("BASE COLLECTION ERROR: incomplete node census; baseline-error covers setup/runtime errors only")
                base_nodes=[n for n in json.loads(base_census.read_text()) if not any(t in n for t in manifest.values())]
            ledger={"schema":1,"base_sha":policy.commit(os.environ["CENSUS_BASE_SHA"]),
                    "head_sha":hosted.git("rev-parse","HEAD"),"run_id":os.environ["GITHUB_RUN_ID"],
                    "run_attempt":os.environ["GITHUB_RUN_ATTEMPT"],"suite":suite,
                    "shard":int(os.environ.get("SHARD_INDEX","1")),"replica":int(os.environ.get("REPLICA","1")),
                    "files":base_targets,"nodes":base_nodes}
            (report.parent/"base-census.json").write_text(json.dumps(ledger,indent=2)+"\n",encoding="utf-8")
        collected=[]
        if flags['canaries'] or flags['node_census'] or node_bucket:
            collection_code = subprocess.call([*command, "-n", "0", "--collect-only", "--junitxml=" + str(collection_raw)], env=env)
            collection_cases = list(ET.parse(collection_raw).getroot().iter("testcase"))
            if not collection_ok(collection_code,collection_cases):
                raise ValueError("HEAD COLLECTION ERROR: incomplete node census; baseline-error covers setup/runtime errors only")
            collected = json.loads(census.read_text(encoding="utf-8"))
        if nightly_nodes:
            deferred = nightly_deselections(collected, set(nightly_nodes), manifest.values())
            command.extend("--deselect=" + node for node in sorted(deferred))
            collected = [node for node in collected if node not in deferred]
        if node_bucket:
            bucket_nodes = [node for node in collected if node.partition("::")[0] == node_bucket["file"]]
            partitions = partition_nodes(bucket_nodes, node_bucket["buckets"])
            excluded = set(bucket_nodes) - partitions[node_bucket["bucket"]]
            # Pytest normally treats --deselect as a prefix, which can also remove another scenario family.
            if excluded:
                env["TRUSTED_BUCKET_DESELECTION_COUNT"] = str(len(excluded))
                command.extend(["-p", "trusted_ci", *("--deselect=" + node for node in sorted(excluded))])
            collected = [node for node in collected if node not in excluded]
        # The parent retains the collection snapshot; the test process cannot change this in-memory copy.
        env.pop("TRUSTED_COLLECTION_OUTPUT")
        env["PW_TRACE_MODE"] = "off"
        capture = os.getenv("CI_RECORD_TEST_IMPACT") == "true" and not partial
        if capture:
            coverage_data = folder / "coverage"
            env["COVERAGE_FILE"] = str(coverage_data)
            command += ["--cov=apps", "--cov=packages", "--cov=migrations", "--cov-context=test", "--cov-report="]
            if suite == "browser":
                env["CI_IMPACT_ASSET_DIR"] = str(folder)
        code = subprocess.call([*command, "-n", workers, "--dist", "worksteal", "--hosted-deselected-output=" + str(deselected),
                                "--junitxml=" + str(raw)], env=env)
        if flags['canaries'] and code != 1:
            raise ValueError("Intentional FAIL/ERROR sentinels must produce pytest exit 1")
        if not flags['canaries'] and code not in ((0, 1, 5) if partial else (0, 1)):
            raise ValueError('Pytest execution/collection did not complete')
        parsed = ET.parse(raw)
        cases=list(parsed.getroot().iter('testcase'))
        selected = canaries.verify_cases(cases, manifest, collected, allow_empty=partial) if flags['canaries'] else [canaries.node(c) for c in cases]
        if not flags['canaries'] and (flags['node_census'] or node_bucket) and sorted(selected)!=sorted(collected):
            raise ValueError('Reported nodes differ from trusted collection')
        for parent in parsed.getroot().iter():
            for child in list(parent):
                if child.tag == "testcase" and any(t in canaries.node(child) for t in manifest.values()):
                    parent.remove(child)
        # Recompute suite counts; raw report remains the authoritative sentinel record.
        for parent in parsed.getroot().iter("testsuite"):
            cases = list(parent.iter("testcase"))
            parent.set("tests", str(len(cases)))
            for attribute, value in (("failures", "failed"), ("errors", "error"), ("skipped", "skipped")):
                parent.set(attribute, str(sum(canaries.outcome(c) == value for c in cases)))
        parsed.write(report, encoding="utf-8", xml_declaration=True)
        if capture:
            from coverage.exceptions import CoverageException

            try:
                passed = {canaries.node(c) for c in parsed.getroot().iter("testcase") if canaries.outcome(c) == "passed"}
                observed = set(selected)
                impact = impact_coverage.observations(coverage_data, Path.cwd(), observed)
                if suite == "browser":
                    impact_coverage.add_browser_observations(impact, folder, Path.cwd(), observed,
                                                             TRUSTED / "scripts/affected_tests.py")
                impact["incomplete"] = sorted({node.split("::", 1)[0] for node in set(selected) - passed})
                report.with_suffix(".impact.json").write_text(json.dumps(impact) + "\n", encoding="utf-8")
            except (CoverageException, OSError, ValueError) as error:
                print("::warning::Test impact data unavailable (" + type(error).__name__ + ")")
        census.write_text(json.dumps(collected) + "\n", encoding="utf-8")
        report.with_suffix(".selection.json").write_text(json.dumps(selected) + "\n", encoding="utf-8")
        filtered_deselected = [n for n in json.loads(deselected.read_text()) if not any(t in n for t in manifest.values())]
        deselected.write_text(json.dumps(filtered_deselected) + "\n", encoding="utf-8")
        if node_bucket:
            if not excluded.issubset(filtered_deselected):
                raise ValueError("Pytest did not deselect the other bucket")
            report.with_suffix(BUCKET_COLLECTION_SUFFIX).write_text(json.dumps(bucket_nodes) + "\n", encoding="utf-8")
        if flags['canaries']:
            ledger = {"schema": 1, "sha": hosted.git("rev-parse", "HEAD"), "tree": hosted.git("rev-parse", "HEAD^{tree}"),
                      "run_id": os.environ["GITHUB_RUN_ID"], "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
                      "sentinels": manifest, "raw_sha256": canaries.sha(raw), "collection_sha256": canaries.sha(census)}
            report.with_suffix(".canaries.json").write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
        return int(any(canaries.outcome(c) in {"failed", "error"} for c in parsed.getroot().iter("testcase")))


def invocation_receipt(targets, suite, report, extra, workers, base_targets, *, partial=False, nightly_nodes=(),
                       node_bucket=None):
    code = invocation(targets, suite, report, extra, workers, base_targets, partial=partial,
                      nightly_nodes=nightly_nodes, node_bucket=node_bucket)
    files = (report, report.with_suffix(".selection.json"), report.with_suffix(".deselected.json"))
    if node_bucket:
        files += (report.with_suffix(BUCKET_COLLECTION_SUFFIX),)
    impact = report.with_suffix(".impact.json")
    if os.getenv("CI_RECORD_TEST_IMPACT") == "true" and impact.is_file():
        files += (impact,)
    return {"file": report.name, "exit_code": code, "sha256": {p.name: canaries.sha(p) for p in files}}


def registry_at_revision(revision):
    try:
        raw = policy.read_file(revision, QUARANTINE)
        if raw is None:
            raise ValueError("registry is missing")
        text = raw.decode("utf-8")
        registry = decode_registry(text, utc_today())
        # Compare the source of each row without making its neighbours or position part of its identity.
        decoder = json.JSONDecoder()
        separators = re.compile(r"[ \t\r\n,]*")
        end = text.index("[") + 1
        entries = {}
        for node, row in registry.items():
            start = separators.match(text, end).end()
            _, end = decoder.raw_decode(text, start)
            entries[node] = (row, text[start:end])
        return raw, entries
    except (OSError, subprocess.CalledProcessError):
        raise ValueError("Cannot read trusted quarantine registry: " + QUARANTINE) from None
    except (ValueError, RecursionError) as error:
        raise ValueError(f"Invalid quarantine registry {QUARANTINE}: {error}") from None


def quarantine_policy(base, candidate, known_before, known_after, *,
                      allow_new_flakes, repository, check_history=True):
    base_retired_raw, base_retired = policy.retired_at_revision(base)
    retired = set(base_retired)
    if candidate != base:
        _, candidate_retired = policy.retired_at_revision(candidate, allow_legacy=base_retired_raw is None)
        retired.update(candidate_retired)
    after_raw, entries = registry_at_revision(candidate)
    current = policy.known_failure_classes(known_after)
    overlap = current.keys() & entries.keys()
    if overlap:
        raise ValueError("Known-failure and quarantine entries must be disjoint: " + ", ".join(sorted(overlap)))
    before_raw, before = (after_raw, entries) if base == candidate else registry_at_revision(base)
    moved = policy.moved_failure_classes(known_before, current)
    new_flakes = set()
    if (allow_new_flakes and entries.keys() - before.keys()
            and pr_changed_files(base, candidate, policy.git) == {QUARANTINE}):
        new_flakes = policy.quarantine_change(before_raw, after_raw, known_before, known_after,
                                             retired=retired, repository=repository, check_history=check_history)
    honoured = {node: row for node, (row, source) in entries.items()
                if node not in retired and ((node in before and source == before[node][1])
                                            or moved.get(node) == row["reason"].split(":", 1)[0].strip()
                                            or node in new_flakes)}
    return {node: row for node, (row, _) in entries.items()}, honoured


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("select", "context", "plan", "run"))
    parser.add_argument("--base-sha")
    parser.add_argument("--measurement", choices=("true", "false"), default="false")
    parser.add_argument("--suite", choices=("unit", "browser"))
    parser.add_argument("--shard", type=int)
    parser.add_argument("--replica", type=int, default=1)
    parser.add_argument("--plan-sha256")
    args = parser.parse_args()
    if args.mode == "select":
        select()
        return
    if args.mode == "context":
        if args.measurement == "true":
            output({"base_sha": pinned_root()["sha"]})
        else:
            policy.ci_context()
        return
    base = policy.commit(args.base_sha)
    measurement = args.measurement == "true"
    pr_unit_only = os.getenv("CI_PR_UNIT_ONLY") == "true"
    if args.mode == "plan":
        candidate = plan(base, measurement, pr_unit_only=pr_unit_only)
    else:
        candidate = runner_plan(base, measurement, args.suite, args.shard, args.plan_sha256, pr_unit_only=pr_unit_only)
    reports = Path(".run/reports")
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "shard-plan.json").write_text(json.dumps(candidate, indent=2) + "\n", encoding="utf-8")
    seal = hosted.digest(candidate)
    if args.mode == "plan":
        values = {"plan_sha256": seal, "replicas": json.dumps(candidate["replicas"]), "base_sha": candidate["base_sha"]}
        values.update({suite + "_matrix": json.dumps(list(range(1, len(candidate["suites"][suite]["shards"]) + 1)))
                       for suite in ("unit", "browser")})
        values.update({suite + "_count": len(row["shards"]) for suite, row in candidate["suites"].items()})
        if "selection" in candidate:
            selected = sorted({path for shard in candidate["suites"]["unit"]["shards"] for path in shard["files"]})
            unit_count = sum(not Path(path).name.startswith("test_browser") for path in test_inventory())
            affected = json.dumps(selected)
            # NEEDS_JSON includes the escaped list, up to 64 KiB of compressed plan, and the other job outputs.
            if len(selected) < unit_count and len(json.dumps(affected)) <= AFFECTED_UNIT_OUTPUT_LIMIT:
                values["affected_unit_files"] = affected
        output(values)
        return
    if seal != args.plan_sha256 or args.replica not in candidate["replicas"] or args.suite is None:
        raise ValueError("Runner plan identity differs from the trusted plan")
    shards = candidate["suites"][args.suite]["shards"]
    if type(args.shard) is not int or not 1 <= args.shard <= len(shards):
        raise ValueError("Invalid shard")
    workers = str(settings()[args.suite + "_workers"])
    shard = shards[args.shard - 1]
    selected = shard["files"]
    node_bucket = shard.get("node_bucket")
    nightly_nodes = [node for node in candidate.get("nightly_nodes", []) if node.partition("::")[0] in selected]
    commands = [("junit.xml", selected, [])]
    timing_file = hosted.TIMING_NODE.partition("::")[0]
    if args.suite == "unit" and timing_file in selected:
        deselect_timing = ["--deselect=" + hosted.TIMING_NODE]
        commands[0][2].extend(deselect_timing)
        # The gate expects the isolated timing report on every shard listing its file.
        secondary = node_bucket and node_bucket["file"] == timing_file and node_bucket["bucket"] != 0
        commands.append(("junit-timing.xml", [hosted.TIMING_NODE], deselect_timing if secondary else []))
    receipt = {"schema": 1, "sha": candidate["sha"], "tree": candidate["tree"], "plan_sha256": seal,
               "suite": args.suite, "shard": args.shard, "replica": args.replica,
               "run_id": os.environ["GITHUB_RUN_ID"], "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"], "reports": []}
    for name, targets, extra in commands:
        report = reports / name
        base_targets=None
        if hardening.load()['node_census'] and name=="junit.xml":
            base_dir=Path(os.environ["CENSUS_BASE_DIR"]).resolve()
            files=subprocess.check_output(["git","-C",str(base_dir),"ls-files","tests"],text=True).splitlines()
            files=sorted(p for p in files if policy.re.fullmatch(r"tests/(?:[\w-]+/)*test_[\w-]+\.py",p)
                         and Path(p).name.startswith("test_browser")== (args.suite=="browser"))
            files = sorted(census_files(candidate, files))
            count=len(candidate["suites"][args.suite]["shards"])
            base_targets=[p for index,p in enumerate(files) if index%count==args.shard-1]
        receipt["reports"].append(invocation_receipt(
            targets, args.suite, report, extra, "0" if name == "junit-timing.xml" else workers,
            base_targets, partial="selection" in candidate,
            nightly_nodes=nightly_nodes if name == "junit.xml" else (),
            node_bucket=node_bucket if name == "junit.xml" else None))
    if hardening.load()['node_census']:receipt["base_census_sha256"]=canaries.sha(reports/"base-census.json")
    (reports / "shard-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
