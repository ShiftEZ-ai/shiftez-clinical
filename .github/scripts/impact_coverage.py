"""Reduce coverage from verified test reports to file ownership."""

import re
import runpy
from pathlib import Path

from canary_evidence import sha
from latest_reports import artifact_shard, validate_selected_reports
from working_policy import decode


def observations(coverage_file, root, observed):
    from coverage import CoverageData

    if not coverage_file.is_file():
        raise ValueError("Missing test impact coverage")
    data = CoverageData(basename=str(coverage_file))
    data.read()
    owners, unattributed = {}, set()
    outside_checkout = False
    for filename in data.measured_files():
        source = Path(filename).resolve()
        if not source.is_relative_to(root):
            outside_checkout = True
            continue
        path = source.relative_to(root).as_posix()
        contexts = {context for line in data.contexts_by_lineno(filename).values() for context in line}
        for context in contexts:
            node, _, phase = context.rpartition("|")
            if node in observed and phase in {"setup", "run", "teardown"}:
                owners.setdefault(path, set()).add(node.split("::", 1)[0])
            else:
                unattributed.add(path)
    return {"schema": 1, "owners": {path: sorted(files) for path, files in sorted(owners.items())},
            "unattributed": sorted(unattributed), "outside_checkout": outside_checkout,
            "observed": sorted({node.split("::", 1)[0] for node in observed})}


def add_browser_observations(impact, directory, root, observed, selector_path):
    selector = runpy.run_path(str(selector_path))
    modules, importers = selector["web_graph"](root)
    dependencies = {source: set() for source in modules}
    for dependency, consumers in importers.items():
        for consumer in consumers:
            dependencies[consumer].add(dependency)
    source_root = root / "apps/web/src"
    public_root = root / "apps/web/public"
    attributed = set()
    owners = {}
    for log in sorted(directory.glob("browser-assets-*.jsonl")):
        for record in log.read_bytes().splitlines():
            node, assets = decode(record)
            if node not in observed:
                continue
            sources = set()
            for request in assets:
                relative = request.removeprefix("/assets/")
                version, _, name = relative.partition("/")
                if re.fullmatch(r"[a-f0-9]{64}", version):
                    relative = name
                if not relative or any(part in {"", ".", ".."} for part in relative.split("/")):
                    continue
                public = (public_root / "assets" / relative).resolve()
                if public.is_relative_to(public_root) and public.is_file():
                    sources.add(public)
                if relative.endswith(".js"):
                    module = (source_root / relative).with_suffix(".ts").resolve()
                    if module in modules:
                        sources.update(selector["closure"](dependencies, {module}))
            if not sources:
                continue
            attributed.add(node)
            test_file = node.split("::", 1)[0]
            sources.add(public_root / "index.html")
            for source in sources:
                owners.setdefault(source.relative_to(root).as_posix(), set()).add(test_file)
    for source, tests in sorted(owners.items()):
        impact["owners"][source] = sorted(set(impact["owners"].get(source, [])) | tests)
    impact["frontend_incomplete"] = sorted({node.split("::", 1)[0] for node in observed - attributed})


def merge_observations(plan, reports, run_id):
    if "selection" in plan or plan["smoke"] or plan["replicas"] not in ([1], [1, 2]):
        raise ValueError("Test impact requires a full first-attempt plan")
    validate_selected_reports(plan, reports)
    owners, unattributed, incomplete, frontend_incomplete, planned = {}, set(), set(), set(), set()
    for folder in sorted(reports.iterdir()):
        attempt, (suite, index, _) = artifact_shard(folder)
        if attempt != "1":
            raise ValueError("Test impact requires all shards from the first attempt")
        targets = set(plan["suites"][suite]["shards"][index - 1]["files"])
        planned.update(targets)
        receipt_paths = list(folder.rglob("shard-receipt.json"))
        if len(receipt_paths) != 1:
            raise ValueError("Expected one verified receipt per test impact shard")
        receipt_path = receipt_paths[0]
        receipt = decode(receipt_path.read_bytes())
        observed = set()
        for report in receipt["reports"]:
            path = receipt_path.parent / Path(report["file"]).with_suffix(".impact.json")
            if path.is_symlink() or not path.is_file() or sha(path) != report["sha256"].get(path.name):
                raise ValueError("Missing or changed test impact observations")
            data = decode(path.read_bytes())
            files = set(data["observed"])
            if data["schema"] != 1 or data["outside_checkout"] or not set(data["incomplete"]) <= files <= targets:
                raise ValueError("Test impact observations escaped the planned checkout or shard")
            observed.update(files)
            incomplete.update(data["incomplete"])
            unattributed.update(data["unattributed"])
            if suite == "browser":
                if not set(data["frontend_incomplete"]) <= files:
                    raise ValueError("Unresolved browser coverage lies outside its shard")
                frontend_incomplete.update(data["frontend_incomplete"])
            for source, tests in data["owners"].items():
                if not set(tests) <= files:
                    raise ValueError("Test impact owner has no matching execution")
                owners.setdefault(source, set()).update(tests)
        incomplete.update(targets - observed)
        if suite == "browser":
            frontend_incomplete.update(targets - observed)
    return {"schema": 1, "sha": plan["sha"], "tree": plan["tree"], "run_id": run_id, "run_attempt": "1",
            "replicas": plan["replicas"],
            "inventory_sha256": plan["inventory_sha256"], "tests": sorted(planned), "incomplete": sorted(incomplete),
            "unattributed": sorted(unattributed), "frontend_incomplete": sorted(frontend_incomplete),
            "owners": {path: sorted(files) for path, files in sorted(owners.items())}}
