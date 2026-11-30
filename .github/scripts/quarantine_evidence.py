"""Verify exact-node quarantine citations against retained CI shard evidence."""
from datetime import datetime
from io import BytesIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile
from zlib import error as ZipDataError

import canary_evidence as canaries
from hosted_ci import TIMING_NODE, digest
from quarantine_registry import canonical_node
import stale_evidence as github
import working_policy as policy

FIRST_ATTEMPT_GATE = datetime.fromisoformat("2026-11-28T10:20:10Z")
RUN_EVENTS = {"pull_request", "merge_group", "push", "schedule", "workflow_dispatch"}
PRODUCERS = (github.WORKFLOW, ".github/workflows/ci-tests.yml", ".github/actions/")


def artifact(repository, run, artifacts, name):
    matches = [row for row in artifacts if row["name"] == name]
    if len(matches) != 1:
        raise ValueError(f"expected one retained {name} artifact")
    if matches[0]["expired"] is True:
        raise ValueError(f"{name} artifact expired")
    return ZipFile(BytesIO(github.artifact_bytes(repository, run, matches[0])))


def read_member(archive, name):
    matches = [item for item in archive.infolist() if item.filename == name]
    if len(matches) != 1 or matches[0].file_size > 32_000_000:
        raise ValueError(f"missing, duplicate or oversized {Path(name).name} in shard evidence")
    return archive.read(matches[0])


def bind_source(run, plan):
    sha, base, tree = (policy.commit(plan[key]) for key in ("sha", "base_sha", "tree"))
    head = policy.commit(run["head_sha"])
    if run["event"] != "pull_request" and sha != head:
        raise ValueError("tested commit differs from the CI run head")
    try:
        parents = policy.git("rev-list", "--parents", "-n", "1", sha).decode().split()
    except subprocess.CalledProcessError:
        policy.fetch(sha, sha)
        parents = policy.git("rev-list", "--parents", "-n", "1", sha).decode().split()
    if policy.tree(sha) != tree:
        raise ValueError("tested tree differs from the CI plan")
    kind = run["event"]
    if kind == "pull_request" and parents != [sha, base, head]:
        raise ValueError("tested PR merge commit does not bind its target and CI run head")
    if kind == "merge_group":
        if not run["head_branch"].startswith("gh-readonly-queue/"):
            raise ValueError("CI run has no merge-queue ref")
        policy.require_ancestor(base, sha, "tested commit is not based on its merge group")
    if kind in {"pull_request", "merge_group"}:
        policy.require_ancestor(base, "HEAD", "CI plan base is outside protected history")
        if policy.git("diff", "--name-only", base, sha, "--", *PRODUCERS):
            raise ValueError("cited run changed its CI artifact producers")
    else:
        policy.require_ancestor(sha, "HEAD", "CI run head is outside protected history")
    return (head, tree), base if kind == "merge_group" else None


def report_cases(archive, prefix, report, evidence, files):
    for path in (report, report.with_suffix(".selection.json"), report.with_suffix(".deselected.json")):
        path.write_bytes(read_member(archive, prefix + path.name))
    return canaries.report_cases(report, evidence, selected_scope=files)


def shard_outcomes(repository, run, artifacts, plan, shard, node, legacy):
    suite, index, replica = shard
    name = f"ci-test-1-{suite}-{index}-{replica}"
    with artifact(repository, run, artifacts, name) as archive:
        receipt_name = "shard-receipt.json"
        available = [folder for folder in ("", "reports/") if folder + receipt_name in archive.namelist()]
        if len(available) != 1:
            raise ValueError("expected one shard receipt location")
        prefix = available[0]
        receipt = policy.decode(read_member(archive, prefix + receipt_name))
        binding = (receipt["schema"], receipt["run_id"], receipt["run_attempt"], receipt["sha"],
                   receipt["tree"], receipt["plan_sha256"], receipt["suite"], receipt["shard"], receipt["replica"])
        if (binding != (1, str(run["id"]), "1", plan["sha"], plan["tree"], digest(plan), *shard)
                or any(type(receipt[key]) is not int for key in ("schema", "shard", "replica"))):
            raise ValueError("shard receipt differs from the cited run, tested source or plan")
        files = plan["suites"][suite]["shards"][index - 1]["files"]
        names = ["junit.xml"]
        if suite == "unit" and TIMING_NODE.split("::", 1)[0] in files:
            names.append("junit-timing.xml")
        if [row["file"] for row in receipt["reports"]] != names:
            raise ValueError("missing or unexpected invocation reports")
        with TemporaryDirectory(prefix="quarantine-evidence-") as scratch:
            observations = []
            for row in receipt["reports"]:
                report = Path(scratch) / row["file"]
                cases = report_cases(archive, prefix, report, row, files if "selection" in plan else ())
                found = [canaries.outcome(case) for case in cases if canonical_node(canaries.node(case)) == node]
                observations.extend(found)
                if "retry" in row:
                    retry = canaries.retry_path(report, row["retry"], allow_retry=legacy)
                    cases = report_cases(archive, prefix, retry, row["retry"], ())
                    recovered = [canaries.outcome(case) for case in cases if canonical_node(canaries.node(case)) == node]
                    if recovered and (found != ["failed"] or len(recovered) != 1):
                        raise ValueError("retry did not follow a failure of the cited node")
                    if recovered == ["passed"]:
                        observations.append("passed")
    if observations not in (["passed"], ["failed"], ["failed", "passed"]):
        raise ValueError("the exact node has no complete pass or failure observation")
    return set(observations)


def read_run(repository, run_id, node):
    run = policy.decode(github.github_get(repository, f"runs/{run_id}"))
    if (type(run["id"]) is not int or str(run["id"]) != run_id or run["status"] != "completed"
            or run["repository"]["id"] != policy.REPOSITORY or run["head_repository"]["id"] != policy.REPOSITORY
            or run["path"] != github.WORKFLOW or run["event"] not in RUN_EVENTS):
        raise ValueError("expected a completed CI run from this repository and workflow")
    try:
        legacy = datetime.fromisoformat(run["created_at"]) < FIRST_ATTEMPT_GATE
    except (TypeError, ValueError):
        raise ValueError("invalid CI run creation time") from None
    artifacts = list(github.run_artifacts(repository, run))
    with artifact(repository, run, artifacts, "ci-plan-1") as archive:
        plan = policy.decode(read_member(archive, "shard-plan.json"))
    replicas = plan["replicas"]
    if (type(plan["schema"]) is not int or plan["schema"] != 1 or plan["smoke"] is not False
            or replicas not in ([1], [1, 2]) or any(type(replica) is not int for replica in replicas)
            or set(plan["suites"]) != {"unit", "browser"}):
        raise ValueError("expected a CI shard plan for the first attempt")
    source, base = bind_source(run, plan)
    file = node.split("::", 1)[0]
    shards = [(suite, index) for suite, data in plan["suites"].items()
              for index, shard in enumerate(data["shards"], 1) if file in shard["files"]]
    if len(shards) != 1:
        raise ValueError("the cited node's file has no unique planned shard")
    observations = set()
    for replica in replicas:
        observations.update(shard_outcomes(repository, run, artifacts, plan, (*shards[0], replica), node, legacy))
    return source, base, observations


def require_recovery(repository, node, run_ids):
    results = []
    for run_id in run_ids:
        try:
            results.append(read_run(repository, run_id, node))
        except ValueError as error:
            # Report only the policy's own messages. Decode failures may contain artifact content.
            reason = str(error) if type(error) is ValueError and error.args else "invalid evidence format"
            raise ValueError(f"quarantine evidence for {node}: CI run {run_id} refused ({reason})") from None
        except (AttributeError, BadZipFile, KeyError, OSError, ParseError, RuntimeError, TypeError,
                ZipDataError, subprocess.SubprocessError):
            raise ValueError(f"quarantine evidence for {node}: CI run {run_id} or its artifacts are unreadable") from None
    first_source, first_base, _ = results[0]
    if (any(source != first_source for source, _, _ in results)
            and (first_base is None or any(base != first_base for _, base, _ in results))):
        raise ValueError(f"quarantine evidence for {node}: cited CI runs tested different sources")
    failed = {run_id for run_id, (_, _, outcomes) in zip(run_ids, results, strict=True) if "failed" in outcomes}
    passed = {run_id for run_id, (_, _, outcomes) in zip(run_ids, results, strict=True) if "passed" in outcomes}
    if not failed or not passed or len(failed | passed) < 2:
        raise ValueError(f"quarantine evidence for {node}: need a failure and a pass in distinct CI runs")
