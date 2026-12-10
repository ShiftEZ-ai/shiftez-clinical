"""Compare candidate evidence with target policy using only the protected dev verifier."""
import argparse
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

TRUSTED = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(TRUSTED / "ci")]
import working_policy as policy
import known_skips
import canary_evidence
import hosted_ci as hosted
import node_census
import hardening
from impact_coverage import merge_observations
from trusted_ci import (BUCKET_COLLECTION_SUFFIX, MAIN_BROWSER_SWEEP, PR_UNIT_ONLY, affected_files, census_files,
                        default_branch_pr, main_browser_sweep, main_browser_sweep_shards,
                        partition_nodes, pr_changed_files, pr_required_files, pr_scope, pr_test_controls, pr_unit_files,
                        pr_unit_shards, quarantine_policy, quarantine_revision,
                        require_plan_allowance_date, settings, unit_scope, verify_nightly_selection)
from quarantine_registry import QUARANTINE, QUARANTINE_RETIRED, expired_issue_summary, utc_today
from latest_reports import artifact_shard, earlier_reports, planned_shards, validate_selected_reports
import stale_evidence
from test_budgets import BUDGET_PATH, check_reports as check_test_budgets
from ci_budget_evidence import evidence as weekly_budget_evidence

TEST_BUDGET_ROLLOUT = 1

RENAME_CONTEXT_PATHS = (
    ".github/scripts/hosted_ci.py", ".github/scripts/sentinel_plugin.py", ".github/scripts/trusted_ci.py",
    ".github/workflows/ci-tests.yml", ".github/workflows/ci.yml",
    "ci/known-skips.json", "ci/quarantine_registry.py", "conftest.py",
    "pyproject.toml", "requirements/build.lock", "requirements/postgres.lock", "requirements/test.lock",
    "tests/__init__.py", "tests/conftest.py", "tests/quarantine.json", "tests/quarantine.py",
)
# Re-review the hooks, autouse fixtures and runner inputs before refreshing this Git tree seal.
RENAME_CONTEXT_SHA256 = "394e2de40aed2df9ee8e60343d522b2e1f76cd28fbe333cf2e65313053d9c8bf"


def git(*args):
    return subprocess.check_output(["git", "-C", str(TRUSTED), *args], stderr=subprocess.DEVNULL)


def policy_context(data, kind, candidate):
    if kind == "pull_request":
        return data["pull_request"]["base"]["ref"], policy.pr_test_base(data, candidate)
    if kind == "merge_group":
        return data["merge_group"]["base_ref"].removeprefix("refs/heads/"), policy.commit(data["merge_group"]["base_sha"])
    if kind == "schedule":
        if candidate != git("rev-parse", "HEAD").decode().strip():
            raise ValueError("Nightly evidence must use the pinned dev source")
        return policy.default_branch(data), candidate
    branch = os.environ["GITHUB_REF"].removeprefix("refs/heads/")
    return branch, policy.push_base(data, branch, candidate) if kind == "push" else candidate


def assert_inventory(plan, raw_inventory, counts, scope=None, *, exact_base=False, pr_unit_only=False,
                     trusted_sha=None, pr_labels=(), sweep=False):
    if plan.get("smoke") is not False or set(plan.get("suites", {})) != {"unit", "browser"}:
        raise ValueError("Public verdict requires both functional suites")
    selected = {"unit": [], "browser": []}
    for row in policy.paths(raw_inventory):
        metadata, _, raw_name = row.partition(b"\t")
        name = raw_name.decode()
        if not policy.re.fullmatch(r"tests/(?:[\w-]+/)*test_[\w-]+\.py", name):
            continue
        if not metadata.startswith((b"100644 blob ", b"100755 blob ")):
            raise ValueError("Selected test must be a regular committed file")
        suite = "browser" if name.rsplit("/", 1)[-1].startswith("test_browser") else "unit"
        selected[suite].append(name)
    partial = "selection" in plan
    empty_suite = partial and any(not row["shards"] for row in plan["suites"].values())
    selected_files = set()
    for suite, expected in selected.items():
        shards = plan["suites"][suite]["shards"]
        actual = [path for row in shards for path in row["files"]]
        count_ok = 1 <= len(shards) <= counts[suite] if partial else len(shards) == counts[suite]
        files_ok = set(actual) <= set(expected) if partial else set(actual) == set(expected)
        if pr_unit_only and suite == "browser":
            count_ok = not shards
        elif sweep:
            count_ok = not shards if suite == "unit" else bool(shards)
        elif not pr_unit_only and partial and not shards:
            count_ok = exact_base
        whole_files_only = len(actual) == len(set(actual)) and all("node_bucket" not in row for row in shards)
        if (not count_ok or not files_ok or not all(row["files"] for row in shards)
                or (not (pr_unit_only and suite == "unit") and not whole_files_only)):
            raise ValueError("Candidate plan omits, duplicates or misclassifies committed test files")
        selected_files.update(actual)
    if pr_unit_only:
        inventory = set(selected["unit"]) | set(selected["browser"])
        if (plan.get("selection") != PR_UNIT_ONLY or plan["replicas"] != [1]
                or scope is None or trusted_sha is None or selected_files != pr_unit_files(
                    scope, inventory, base=plan["base_sha"], candidate=plan["sha"], trusted_sha=trusted_sha,
                    labels=pr_labels)):
            raise ValueError("Unit-only plan differs from the verified pull request selection")
        durations = TRUSTED / "ci/hosted-durations.json"
        if plan.get("duration_sha256") != canary_evidence.sha(durations):
            raise ValueError("Unit-only plan uses different duration weights")
        seconds = hosted.load_durations(durations)["suites"]["unit"]["files"]
        config = settings()
        shards = pr_unit_shards(sorted(selected_files), seconds, counts["unit"], config["unit_shards"],
                               workers=config["unit_workers"])
        if hosted.digest(plan["suites"]["unit"]["shards"]) != hosted.digest(shards):
            raise ValueError("Unit-only plan differs from the verified balanced shards")
    elif sweep:
        durations = TRUSTED / "ci/hosted-durations.json"
        seconds = hosted.load_durations(durations)["suites"]["browser"]["files"]
        expected = main_browser_sweep_shards(sorted(selected["browser"]), seconds, counts["browser"])
        if (plan.get("selection") != MAIN_BROWSER_SWEEP or plan["replicas"] != [1]
                or selected_files != set(selected["browser"])
                or plan.get("duration_sha256") != canary_evidence.sha(durations)
                or hosted.digest(plan["suites"]["browser"]["shards"]) != hosted.digest(expected)):
            raise ValueError("Main browser sweep must run exactly the full browser inventory")
    elif partial:
        if scope is None:
            raise ValueError("Partial selection requires an ordinary pull request targeting a working branch")
        inventory = set(selected["unit"]) | set(selected["browser"])
        if empty_suite:
            required = affected_files(scope, inventory, exact_base=exact_base)
            covered = required is not None and required == selected_files
        else:
            required = pr_required_files(scope, inventory, exact_base=exact_base)
            covered = required <= selected_files
        if plan["selection"] != {"reason": "affected"} or not covered:
            raise ValueError("Partial selection disagrees with the PR scope or omits required test files")
    return selected_files


def required_producers(raw, plan=None):
    needs = policy.decode(raw)
    expected = dict.fromkeys(("checks", "static", "unit", "browser"), "success")
    kind = os.getenv("GITHUB_EVENT_NAME")
    if plan is not None and (kind == "pull_request" and "selection" in plan
                             or kind == "push" and plan.get("selection") == MAIN_BROWSER_SWEEP):
        for suite in ("unit", "browser"):
            if not plan["suites"][suite]["shards"]:
                expected[suite] = "skipped"
    if {job: row.get("result") for job, row in needs.items()} != expected:
        raise ValueError("Every selected producer must run and succeed")


def verify_canaries(reports, *, allow_product_errors, **options):
    canary_evidence.verify_directory(reports, allow_product_errors=allow_product_errors, **options)
    archive = earlier_reports(reports)
    if archive.is_symlink():
        raise ValueError("Invalid earlier shard artifact directory")
    if any(archive.rglob("shard-receipt.json")):
        canary_evidence.verify_directory(archive, allow_product_errors=True, **options)


def verify_bucket_reports(plan, reports, first_receipts):
    buckets = [(index, row["node_bucket"]) for index, row in enumerate(plan["suites"]["unit"]["shards"], 1)
               if "node_bucket" in row]
    if not buckets:
        return
    # collect_reports has already bound these receipt paths and the selection sidecars to the run and shard.
    latest = {artifact_shard(reports / path.relative_to(reports).parts[0])[1]: path
              for path in reports.rglob("shard-receipt.json")}
    collections = {}
    for index, bucket in buckets:
        identity = ("unit", index, 1)
        file = bucket["file"]
        for path in sorted({first_receipts[identity], latest[identity]}):
            receipt = policy.decode(path.read_bytes())["reports"][0]
            report = path.with_name("junit.xml")
            census = report.with_suffix(BUCKET_COLLECTION_SUFFIX)
            if (census.is_symlink() or not census.is_file()
                    or canary_evidence.sha(census) != receipt["sha256"].get(census.name)):
                raise ValueError("Missing or changed bucket collection for " + file)
            nodes = policy.decode(census.read_bytes())
            if not isinstance(nodes, list) or any(not isinstance(node, str) or node.partition("::")[0] != file
                                                  or not node.partition("::")[2] for node in nodes):
                raise ValueError("Invalid bucket collection for " + file)
            if sorted(nodes) != collections.setdefault(file, sorted(nodes)):
                raise ValueError("Bucket collections disagree for " + file)
            partitions = partition_nodes(nodes, bucket["buckets"])
            selected = policy.decode(report.with_suffix(".selection.json").read_bytes())
            actual = sorted(node for node in selected if node.partition("::")[0] == file)
            if actual != sorted(partitions[bucket["bucket"]]):
                raise ValueError(f"Reported nodes differ from bucket {bucket['bucket']} for {file}")


def pr_stale_evidence(nodes, *, repository, branch, base, candidate, scope):
    if not os.getenv("GH_TOKEN"):
        return {}
    try:
        changed = scope if scope is not None else pr_changed_files(base, candidate, git)
        if changed is None or policy.KNOWN in changed:
            return {}
        untouched = {node for node in nodes if node.split("::", 1)[0] not in changed}
        if not untouched:
            return {}
        tip = policy.fetch("refs/heads/" + branch)
        return stale_evidence.confirmed_nodes(repository, git, tip, base, untouched, branch)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def require_current_base(base, candidate, default):
    """Refuse a CI or test control change when other control changes reached the default branch after its base."""
    # ponytail: the default branch is read once, when this gate runs. A pull request with a green gate that waits
    # on another required check can still merge after another control change lands. A merge queue or a strict
    # required check closes that gap for every pull request.
    # Both sides classify what the unit selector classifies, so quarantine retirements never count as controls.
    control = pr_test_controls(unit_scope(pr_changed_files(base, candidate, git)), base, candidate)
    if control is None:
        return
    unreadable = (OSError, ValueError, subprocess.SubprocessError)
    try:
        tip = policy.fetch("refs/heads/" + default)
    except unreadable:
        raise ValueError(f"Pipeline control {control} changed here and {default} could not be read; "
                         f"merge {default} and push") from None
    if tip == base:
        return
    advice = f"{default} is now {tip[:12]}; merge {default} and push"
    try:
        policy.require_ancestor(base, tip, "the tested base is not in its history")
        # The net range is what the run did not test; a control change reverted within it changes nothing.
        landed = pr_test_controls(unit_scope(pr_changed_files(base, tip, git)), base, tip)
    except unreadable:
        raise ValueError(f"Pipeline control {control} changed here and {default} changes since tested base "
                         f"{base[:12]} could not be read; {advice}") from None
    if landed is not None:
        raise ValueError(f"Pipeline control {control} changed here and {landed} changed on {default} since tested "
                         f"base {base[:12]}; {advice}")


def stale_options(kind, branch, data, base, candidate, scope):
    default = policy.default_branch(data)
    if kind == "pull_request" and branch == default:
        return {"stale_lookup": partial(pr_stale_evidence, repository=data["repository"]["full_name"],
                                        branch=default, base=base, candidate=candidate, scope=scope)}
    if kind == "schedule" and branch == default and candidate == os.getenv("GITHUB_SHA"):
        return {"nightly": True}
    return {}


def rename_context(base, candidate, nodes, maker):
    for revision in (base, candidate, "HEAD"):
        inputs = git("ls-tree", "-z", revision, "--", *RENAME_CONTEXT_PATHS)
        if hashlib.sha256(inputs).hexdigest() != RENAME_CONTEXT_SHA256:
            return False
    quarantine = policy.decode(policy.read_file(base, QUARANTINE))
    skips = policy.decode(policy.read_file(base, "ci/known-skips.json"))["skips"]
    registered = {row["node"] for row in skips}
    for row in quarantine:
        node = row["nodeid"]
        registered.add(node if maker.SAFE_NODE.fullmatch(node) else maker.canonical_node(node))
    return not (nodes & registered)


def compare_census(before, after, ledger, candidate_ledger, census_base, candidate, maker):
    def read_sources(path):
        return policy.read_file(census_base, path), policy.read_file(candidate, path)

    possible, approved = node_census.source_renames(before, after, read_sources, maker.canonical_node)
    if approved:
        paths = policy.paths(git("diff", "--no-renames", "--name-only", "-z", census_base, candidate, "--"))
        modules = {node.split("::", 1)[0].encode() for node in approved}
        # A changed fixture, dependency, or collection hook can change the meaning of the test.
        if (set(paths) - modules - {b"ci/removed-tests.json"}
                or not rename_context(census_base, candidate, set(approved) | set(approved.values()), maker)):
            approved = {}
    allowed = node_census.allowed_removals(
        ledger, candidate_ledger, before, after | possible.keys(), maker.SAFE_NODE.fullmatch)
    return node_census.compare(before, after, allowed, renames=possible, approved_renames=approved)


def bootstrap_verdict(plan, reports, output, candidate, base, census_base, maker, flags):
    if plan["replicas"] != [1, 2] or policy.read_file(candidate, policy.KNOWN) is not None:
        raise ValueError("Bootstrap measurement requires two replicas and no allowance list")
    if flags['canaries']:
        verify_canaries(reports, allow_product_errors=False)
    evidence = maker.ReportEvidence()
    runs = maker.collect_reports(plan, reports, os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"],
                                 output, evidence=evidence)
    known_skips.comparison_runs(runs, set(), release=False)
    if flags['node_census']:
        raw_files = policy.paths(git("ls-tree", "-r", "--name-only", "-z", census_base, "--", "tests"))
        expected = {p.decode() for p in raw_files if policy.re.fullmatch(rb"tests/(?:[\w-]+/)*test_[\w-]+\.py", p)}
        before = node_census.base_nodes(plan, reports, census_base, os.environ["GITHUB_RUN_ID"],
            os.environ["GITHUB_RUN_ATTEMPT"], maker.canonical_node, expected)
        candidate_ledger = policy.read_file(candidate, "ci/removed-tests.json")
        if candidate_ledger is None:
            raise ValueError("Bootstrap node-removal ledger is missing")
        policy.decode(candidate_ledger)
        ledger = policy.read_file(census_base, "ci/removed-tests.json")
        census = compare_census(before, set(runs[0]), ledger, candidate_ledger, census_base, candidate, maker)
        node_census.emit(census, output)
    output.mkdir(parents=True, exist_ok=True)
    if evidence.recovered or evidence.unobserved:
        maker.report_outside(None, runs, output, recovered=evidence.recovered, reruns=evidence.reruns,
                             unobserved=evidence.unobserved)
    measurement = {"schema": 1, "bootstrap": True, "sha": candidate, "tree": plan["tree"],
        "base_sha": base, "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"], "replicas": plan["replicas"], "runs": runs}
    (output / "bootstrap-measurement.json").write_text(json.dumps(measurement, indent=2) + "\n", encoding="utf-8")
    (output / "verdict.json").write_text(json.dumps({"passed": True, "bootstrap": True,
        "reason": "Complete bootstrap measurement; list-cut admission remains required"}) + "\n", encoding="utf-8")
    print("BOOTSTRAP: complete measurement; no existing failure allowance was assumed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    flags=hardening.load()
    plan_path, reports, output = args.plan.resolve(), args.reports.resolve(), args.output.resolve()
    plan = policy.decode(plan_path.read_bytes())
    required_producers(os.environ["NEEDS_JSON"], plan)
    require_plan_allowance_date(plan)
    candidate = policy.commit(os.environ["CANDIDATE_SHA"])
    policy.git = git
    policy.fetch(candidate, candidate)
    data = policy.event()
    kind = os.environ["GITHUB_EVENT_NAME"]
    branch, base = policy_context(data, kind, candidate)
    census_base = base
    policy.fetch(census_base,census_base)
    default = policy.default_branch(data)
    if not policy.working_branch(branch, default):
        raise ValueError("Unsupported branch")
    release = branch == "main" and default != "main"
    if release or branch == "preview":
        dev_tip = policy.fetch("refs/heads/" + default)
        base = policy.accepted_dev_commit(policy.tree(candidate), dev_tip) if release else dev_tip
    source_tree = policy.tree(candidate)
    if plan["sha"] != candidate or plan["tree"] != source_tree or plan["base_sha"] != base:
        raise ValueError("Evidence is not bound to the independently resolved candidate/target")
    if kind == "pull_request" and branch == default:
        require_current_base(base, candidate, default)
    nightly_nodes = verify_nightly_selection(plan, merge_group=kind == "merge_group")
    if nightly_nodes and not flags["node_census"]:
        raise ValueError("Nightly selection requires the base and candidate node census")
    partial = "selection" in plan
    trusted_sha = policy.commit(git("rev-parse", "HEAD").decode().strip())
    budget_raw = policy.read_file(candidate, BUDGET_PATH)
    base_budget = policy.read_file(base, BUDGET_PATH)
    budget_active = budget_raw is not None
    qualify_seed = kind in {"pull_request", "merge_group"} and budget_active and base_budget is None
    if qualify_seed and (partial or nightly_nodes or not (flags["canaries"] or flags["node_census"])):
        raise ValueError("The initial test budget requires full protected first-attempt collection")
    pr_unit_only = plan.get("selection") == PR_UNIT_ONLY
    sweep = main_browser_sweep(data, kind)
    if sweep != (plan.get("selection") == MAIN_BROWSER_SWEEP):
        raise ValueError("Main browser sweep must run exactly the full browser inventory")
    scope = None
    if pr_unit_only:
        if not default_branch_pr(data, kind):
            raise ValueError("Unit-only plan requires a default-branch pull request")
        scope = pr_changed_files(base, candidate, git)
    elif partial and kind == "pull_request":
        scope = pr_scope(data, git, trusted_sha, base, candidate)
    config = settings(plan=plan)
    selected_files = assert_inventory(plan, git("ls-tree", "-r", "-z", candidate, "--", "tests"),
                                      {suite: config[suite + "_shards"] for suite in ("unit", "browser")}, scope,
                                      exact_base=scope is not None and branch == default,
                                      pr_unit_only=pr_unit_only, trusted_sha=trusted_sha,
                                      pr_labels=data["pull_request"]["labels"] if pr_unit_only else (), sweep=sweep)
    if policy.bootstrap(data, kind, base):
        if budget_active or base_budget is not None:
            raise ValueError("Test budgets require the protected verdict")
        if partial:
            raise ValueError("Bootstrap requires the full plan")
        validate_selected_reports(plan, reports)
        sys.path[:0] = [str(TRUSTED / "ci"), str(TRUSTED / ".github/scripts")]
        import make_known_failures as maker
        bootstrap_verdict(plan, reports, output, candidate, base, census_base, maker, flags)
        return
    old, current = policy.read_file(base, policy.KNOWN), policy.read_file(candidate, policy.KNOWN)
    if old is not None and current != old and not policy.removal_only(old, current):
        raise ValueError("Candidate allowance data must only remove existing entries")
    # All code imports resolve under this trusted source, never the candidate or artifact directory.
    sys.path[:0] = [str(TRUSTED / "ci"), str(TRUSTED / ".github/scripts")]
    import make_known_failures as maker
    # Checks verifies history against the event target before fan-out. Verify it here when that check
    # did not run (push) or the tested PR merge commit used a later target.
    check_history = kind == "push" or (kind == "pull_request" and base != data["pull_request"]["base"]["sha"])
    quarantine_registry, quarantine = quarantine_policy(
        base, quarantine_revision(branch, default, base, candidate), old, current,
        allow_new_flakes=base == census_base, repository=data["repository"]["full_name"], check_history=check_history)
    if quarantine:
        maker.write_summary_lines([expired_issue_summary(quarantine, utc_today())])
    first_attempt = maker.first_attempt_gate(plan)
    if flags['canaries']:
        verify_canaries(reports, allow_product_errors=True, partial=partial, allow_retry=first_attempt)
    root_raw = policy.read_file(base, "ci/root-run-evidence.json")
    skips_raw = policy.read_file(base, "ci/known-skips.json")
    if root_raw is None or skips_raw is None:
        raise ValueError("Reviewed target known-skips/root evidence is missing")
    root_evidence = policy.decode(root_raw)
    measured_sha = policy.commit(root_evidence["sha"])
    policy.fetch(measured_sha, measured_sha)
    known_skips.require_measurements(root_evidence)
    skip_list = known_skips.decode_list(skips_raw, root_evidence, maker.SAFE_NODE.fullmatch)
    allowed_skips = {row["node"] for row in skip_list["skips"]}
    if allowed_skips & quarantine.keys():
        raise ValueError("Known-skip and quarantine entries must be disjoint")
    if current is not None:
        failure_list = policy.decode(current)
        if failure_list.get("schema")!=3:raise ValueError("Current failure policy needs class, owner and reason (schema 3)")
        failure_nodes = {row["node"] if isinstance(row, dict) else row
                         for section in ("fails", "unstable") for row in failure_list[section]}
        if allowed_skips & failure_nodes:
            raise ValueError("Known-skip and failure classes must be disjoint")
    def candidate_git(*args):
        return git(*(candidate + a[4:] if a == "HEAD" or a.startswith(("HEAD^", "HEAD:")) else a for a in args)).decode().strip()
    maker.git = candidate_git
    candidate_ledger_allowed = branch == default or policy.release_branch(branch)
    with tempfile.TemporaryDirectory(prefix="trusted-verdict-data-", dir=os.environ["RUNNER_TEMP"]) as scratch:
        data_root = Path(scratch).resolve()
        assert data_root.is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve())
        for path in policy.LISTS:
            if path in {QUARANTINE, QUARANTINE_RETIRED}:
                continue  # The verifier receives the effective quarantine directly.
            raw = current if path == policy.KNOWN else policy.read_file(candidate,path) if flags['node_census'] and path=='ci/removed-tests.json' and candidate_ledger_allowed else policy.read_file(base, path)
            if raw is not None:
                policy.decode(raw)
                destination = data_root / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(raw)
        previous = Path.cwd()
        previous_argv = sys.argv
        try:
            os.chdir(data_root)
            context = maker.context(base)
            if plan["replicas"] != context["replicas"]:
                raise ValueError("Replica count differs from the trusted reader context")
            # After the replica check, so the more specific refusal names a wrong replica count.
            validate_selected_reports(plan, reports)
            evidence = maker.ReportEvidence()
            runs = maker.collect_reports(plan, reports, os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"],
                                         output, listed=failure_nodes | quarantine.keys(),
                                         evidence=evidence, quarantine_nodes=quarantine_registry.keys(),
                                         budget_active=budget_active)
            budget_problem = None
            if budget_raw is None and base_budget is not None:
                budget_problem = "Required test budget is missing"
            elif budget_raw is not None:
                receipts = list(evidence.first_receipts.values())
                try:
                    if len(receipts) != len(planned_shards(plan)):
                        raise ValueError("First-attempt test budget receipts are missing")
                    today = utc_today()
                    # Record named worker crashes before strict timing or functional qualification can refuse them.
                    if (not partial and kind in {"push", "schedule", "workflow_dispatch"} and branch == default
                            and os.environ["GITHUB_RUN_ATTEMPT"] == "1"):
                        weekly = weekly_budget_evidence(plan, reports, receipts, budget_raw, today,
                                                        canary_evidence.node, int(os.environ["GITHUB_RUN_ID"]),
                                                        True)
                        output.mkdir(parents=True, exist_ok=True)
                        (output / "weekly-test-timings.json").write_text(json.dumps(weekly), encoding="utf-8")
                    summary, over = check_test_budgets(receipts, budget_raw, today, canary_evidence.node,
                                                       count=10 if kind == "push" and branch == default else 0,
                                                       trusted_collection=True, qualify_seed=qualify_seed)
                except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as error:
                    budget_problem = f"Invalid test-budget evidence: {error}"
                else:
                    if qualify_seed:
                        maker.write_summary_lines([
                            f"Initial test budget matched protected collection across all {len(receipts)} first-attempt shards."
                        ])
                    if summary:
                        maker.write_summary_lines([summary])
                    if over:
                        maker.write_summary_lines([f"Tests over their p95 cap: {len(over)}", *over[:10]])
                        budget_problem = "Test duration budget exceeded"
            if pr_unit_only:
                verify_bucket_reports(plan, reports, evidence.first_receipts)
            if any(nightly_nodes.intersection(run) for run in runs):
                raise ValueError("Reported tests include nodes deferred to nightly")
            if flags['node_census']:
                raw_files=policy.paths(git("ls-tree","-r","--name-only","-z",census_base,"--","tests"))
                expected_files={p.decode() for p in raw_files if policy.re.fullmatch(rb"tests/(?:[\w-]+/)*test_[\w-]+\.py",p)}
                before_nodes=node_census.base_nodes(plan,reports,census_base,os.environ["GITHUB_RUN_ID"],
                    os.environ["GITHUB_RUN_ATTEMPT"],maker.canonical_node,census_files(plan, expected_files),
                    receipts=evidence.first_receipts.values())
                ledger=policy.read_file(base,"ci/removed-tests.json")
                if ledger is None:raise ValueError("Target node-removal ledger is missing")
                candidate_ledger=policy.read_file(candidate,'ci/removed-tests.json') if candidate_ledger_allowed else ledger
                # The shard checked that the candidate collected every deferred node before excluding it from execution.
                candidate_nodes = set(runs[0]) | nightly_nodes
                census = compare_census(before_nodes, candidate_nodes, ledger, candidate_ledger,
                                        census_base, candidate, maker)
                node_census.emit(census,output)
                if nightly_nodes:
                    maker.write_summary_lines([f"Tests deferred to nightly: {len(nightly_nodes)} (ci/nightly-selection.json)"])
            if release and policy.tree(base) != source_tree:
                raise ValueError("Main execution tree differs from the accepted dev source")
            error_nodes = {row["node"] for row in policy.decode(current)["fails"] if row["class"] == "baseline-error"}
            product_errors = maker.product_error_nodes(
                reports, listed=failure_nodes | quarantine.keys(),
                single_replica=first_attempt, quarantined={} if release else quarantine,
                receipts=evidence.first_receipts.values() or None)
            error_nodes |= maker.mixed_listed_nodes(policy.decode(current), runs)
            outside = {row["node"] for row in maker.outside_observations(policy.decode(current), runs)}
            error_nodes |= product_errors & outside
            recovered = evidence.recovered.keys()
            if budget_active:
                recovered = recovered - evidence.reruns.keys()
                recovered.update(node for node in evidence.reruns
                                 if any(run.get(node) in {"failed", "error"} for run in runs))
            if recovered and (release or allowed_skips & recovered):
                raise ValueError("Release/known-skip execution contains a failure or error")
            compared, skipped = known_skips.comparison_runs(
                runs, allowed_skips, release=release, allowed_errors=error_nodes, quarantined=quarantine)
            print("Known skips: reviewed=" + str(len(allowed_skips)) + "; observed=" + str(len(skipped)))
            if os.getenv("GITHUB_STEP_SUMMARY"):
                with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                    summary.write("Reviewed skips=" + str(len(allowed_skips)) + "; observed SKIP=" + str(len(skipped)) + "\n")
            sys.argv = [str(TRUSTED / "ci/make_known_failures.py"), "--plan", str(plan_path), "--reports", str(reports),
                        "--output", str(output), "--base-sha", base,
                        "--unstable-limit", str(config["unstable_limit"]),
                        "--unstable-issue", str(config["unstable_issue"] or 0),
                        "--unstable-expires-on", str(config["unstable_expires_on"] or ""),
                        "--cleanup-issue", str(config["cleanup_issue"] or 0)]
            maker.main(runs=compared, evidence=evidence, product_errors=product_errors,
                       quarantine=quarantine, release=release, quarantine_registry=quarantine_registry,
                       budget_active=budget_active,
                       **stale_options(kind, branch, data, base, candidate, scope))
            verdict = policy.decode((output / "verdict.json").read_bytes())
            if partial:
                missing_skips = sorted(node for node in allowed_skips if node.split("::", 1)[0] not in selected_files)
                verdict["not_observed"] = sorted(verdict["not_observed"] + missing_skips)
                print("Listed nodes outside the PR selection (not observed): " + str(len(verdict["not_observed"])))
            if verdict.get("passed") is True and budget_problem:
                verdict.update(passed=False, reason=budget_problem)
            if partial or budget_problem:
                (output / "verdict.json").write_text(json.dumps(verdict, indent=2) + "\n", encoding="utf-8")
            if verdict.get("passed") is not True:
                raise ValueError("Trusted known-failure comparison refused the evidence")
            # Shards record test impact only for full plans.
            if (not partial and kind in {"push", "schedule"} and branch == default
                    and os.environ["GITHUB_RUN_ATTEMPT"] == "1"):
                try:
                    impact = merge_observations(plan, reports, os.environ["GITHUB_RUN_ID"])
                    (output / "test-impact.json").write_text(json.dumps(impact, indent=2) + "\n", encoding="utf-8")
                except (OSError, ValueError, KeyError, TypeError) as error:
                    print("::warning::Test impact map unavailable (" + type(error).__name__ + ")")
        finally:
            try:
                maker.write_summary()
            finally:
                sys.argv = previous_argv
                os.chdir(previous)
    print("Trusted verdict: PASS; verifier source=" + git("rev-parse", "HEAD").decode().strip()
          + "; policy base=" + base + "; candidate=" + candidate)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        raise SystemExit("Trusted verdict refused: " + (str(error) if isinstance(error, ValueError) else type(error).__name__)) from None
