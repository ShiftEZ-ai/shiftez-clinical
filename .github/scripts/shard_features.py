"""Detect shard setup requirements without executing candidate test code."""

import argparse
import ast
import base64
from collections import deque
from functools import cache, lru_cache
import gzip
import io
import json
import os
from pathlib import Path
import re
import zlib


MAX_ENCODED_PLAN = 65_536
MAX_PLAN = 2 * 1024 * 1024
WEB_SCAN_VERSION = 2
DATABASE_NAMES = {
    "pg", "postgres", "postgresql", "postgres_worker_url", "postgres_template",
    "worker_postgres_template", "postgres_harness", "disposable_postgres_url",
}
WEB_TERMS = (
    "apps/web/dist", "compiled_client", "client_modules", "bundle_directory",
    "preload_web", "build_web", "index.html", "app.js",
    "web_assets", "asset_url", "sw.js", "/assets/",
    "/api/branding", "/api/admin/branding", "branding.update", "branding.undo",
    "branding.public", "format=print", "'print'", '"print"',
)


def read_plan(plan_file, plan_encoded):
    if plan_file and plan_file.is_file():
        stream = plan_file.open("rb")
    else:
        if not plan_encoded or len(plan_encoded) > MAX_ENCODED_PLAN:
            raise ValueError("Missing or oversized encoded plan")
        stream = gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(plan_encoded, validate=True)))
    with stream:
        raw = stream.read(MAX_PLAN + 1)
    if len(raw) > MAX_PLAN:
        raise ValueError("Oversized shard plan")
    return json.loads(raw)


def shard_files(plan, shard, candidate_sha):
    if not isinstance(plan, dict) or plan.get("sha") != candidate_sha:
        raise ValueError("Shard plan SHA differs from candidate")
    try:
        shards = plan["suites"]["unit"]["shards"]
        if not isinstance(shards, list) or not 1 <= shard <= len(shards):
            raise ValueError("Invalid unit shard")
        files = shards[shard - 1]["files"]
    except (KeyError, TypeError) as error:
        raise ValueError("Missing unit shard files") from error
    if not isinstance(files, list) or not files or any(not isinstance(file, str) or not file for file in files):
        raise ValueError("Invalid unit shard files")
    paths = [Path(file) for file in files]
    if any(path.is_absolute() or path.suffix != ".py" or ".." in path.parts for path in paths):
        raise ValueError("Invalid unit shard paths")
    return paths


def explicit_database_parameter(test):
    # The SQLite-default harness selects this branch only when explicitly parametrized.
    # Its callers already expose that backend through test sources or the generation hook.
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)):
        return False
    getter = test.left
    backend, = test.comparators
    return (isinstance(getter, ast.Call) and isinstance(getter.func, ast.Name) and getter.func.id == "getattr"
            and len(getter.args) == 3 and isinstance(getter.args[0], ast.Name) and getter.args[0].id == "request"
            and isinstance(getter.args[1], ast.Constant) and getter.args[1].value == "param"
            and isinstance(getter.args[2], ast.Constant) and getter.args[2].value == "sqlite"
            and isinstance(backend, ast.Constant) and backend.value in ("pg", "postgres", "postgresql"))


def code_references(node):
    if isinstance(node, ast.If) and explicit_database_parameter(node.test):
        children = node.orelse
    else:
        children = ast.iter_child_nodes(node)
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Attribute):
        yield node.attr
    elif isinstance(node, ast.arg):
        yield node.arg
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    for child in children:
        yield from code_references(child)


def fixture_settings(function):
    for decorator in function.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if not (isinstance(target, ast.Name) and target.id == "fixture"
                or isinstance(target, ast.Attribute) and target.attr == "fixture"):
            continue
        if not isinstance(decorator, ast.Call):
            return function.name, False
        options = {keyword.arg: keyword.value.value for keyword in decorator.keywords
                   if isinstance(keyword.value, ast.Constant)}
        name = options.get("name")
        return name if isinstance(name, str) else function.name, options.get("autouse") is True
    return None, False


def postgres_fixture_requirements(conftest):
    tree = ast.parse(conftest)
    functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    dependencies = {name: {reference for node in nodes for reference in code_references(node)}
                    for name, nodes in module_definitions(tree).items()}
    triggers = DATABASE_NAMES.copy()
    autouse_fixtures = set()
    for function in functions:
        name, autouse = fixture_settings(function)
        if name is not None:
            triggers.add(name)
            if autouse:
                autouse_fixtures.add(name)
            if name != function.name:
                dependencies.setdefault(name, set()).add(function.name)
        if function.name == "pytest_generate_tests":
            for branch in ast.walk(function):
                if not isinstance(branch, ast.If):
                    continue
                guard = list(ast.walk(branch.test))
                if any(isinstance(node, ast.Attribute) and node.attr == "fixturenames" for node in guard):
                    for node in guard:
                        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isidentifier():
                            triggers.add(node.value)
                            dependencies.setdefault(node.value, set()).add(function.name)

    required = DATABASE_NAMES.copy()
    while True:
        dependent = {name for name, references in dependencies.items() if references & required}
        if dependent <= required:
            break
        required.update(dependent)
    names = "|".join(map(re.escape, sorted(required & triggers)))
    pattern = re.compile(r"(?i:postgres)|\b(?:" + names + r")\b")
    return pattern, bool(required & autouse_fixtures)


def read_source(root, path):
    resolved = (root / path).resolve(strict=True)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError("Source path must be a file inside the candidate checkout")
    return resolved.read_text(encoding="utf-8")


def import_statements(tree):
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        # Imports are statements. Expressions cannot contain them.
        for field in ("body", "orelse", "finalbody", "handlers", "cases"):
            pending.extend(getattr(node, field, ()))


def local_helpers(paths, tree):
    for node in import_statements(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
            members = ()
        elif (node.level, node.module) in ((0, "tests"), (1, None)):
            modules = [alias.name for alias in node.names]
            members = ()
        elif node.level <= 1 and node.module:
            modules = [node.module]
            members = tuple(alias.name for alias in node.names)
        else:
            continue
        for module in modules:
            parts = module.split(".")
            if parts[0] == "tests" and len(parts) > 1:
                name = parts[1]
            elif len(parts) == 1:
                name = parts[0]
            else:
                continue
            if name in paths:
                yield paths[name], members if "*" not in members else ()


def module_definitions(tree):
    definitions = {}
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [statement.name]
        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
            names = [alias.asname or alias.name.split(".")[0] for alias in statement.names]
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            names = [name.id for target in targets for name in ast.walk(target) if isinstance(name, ast.Name)]
        else:
            continue
        for name in names:
            definitions.setdefault(name, []).append(statement)
    return definitions


def imported_definitions(definitions, members):
    pending = list(members)
    seen = set()
    while pending:
        for statement in definitions.get(pending.pop(), ()):
            if statement not in seen:
                seen.add(statement)
                yield statement
                pending.extend(name for name in code_references(statement) if name in definitions)


def module_initializers(tree):
    # A named import still executes module statements, decorators, defaults and annotations.
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = statement.args
            annotations = [arg.annotation for arg in ast.iter_child_nodes(args) if isinstance(arg, ast.arg)]
            expressions = [*statement.decorator_list, *args.defaults, *args.kw_defaults, *annotations, statement.returns]
            yield from (ast.Expr(value=expr) for expr in expressions if expr is not None)
        else:
            yield statement


def shard_sources(root, files):
    paths = {path.stem: path.relative_to(root) for path in (root / "tests").glob("*.py") if path.is_file()}

    @cache
    def source(path):
        return read_source(root, path)

    @lru_cache(maxsize=128)
    def definitions(path):
        tree = ast.parse(source(path))
        known = module_definitions(tree)
        # Unrelated test parameter lists can carry marks that only apply when collected.
        initializers = () if path.name.startswith("test_") else tuple(module_initializers(tree))
        return known, initializers

    @cache
    def selected_source(path, members):
        content = source(path)
        tree = None
        if members:
            known, initializers = definitions(path)
            if all(name in known for name in members):
                references = {name for node in initializers for name in code_references(node) if name in known}
                selected = imported_definitions(known, (*members, *sorted(references)))
                tree = ast.Module(body=list(dict.fromkeys((*initializers, *selected))), type_ignores=[])
                content = ast.unparse(tree)
        return content, tree

    @cache
    def imports(path, members):
        content, tree = selected_source(path, members)
        return tuple(local_helpers(paths, tree if tree is not None else ast.parse(content)))

    # Read and parse every planned file before either feature check can short-circuit.
    for file in files:
        imports(file, ())

    def sources(file):
        remaining = deque([(file, (), 0)])
        seen = set()
        while remaining:
            path, members, depth = remaining.popleft()
            if (path, members) in seen:
                continue
            seen.add((path, members))
            content, _ = selected_source(path, members)
            yield content
            if depth < 2:
                remaining.extend((helper, names, depth + 1) for helper, names in imports(path, members))

    return sources


def needs_postgres(fixture_requirements, sources):
    pattern, autouse = fixture_requirements
    return autouse or any(pattern.search(source) for source in sources)


def needs_web_build(path, sources):
    return path.name.startswith(("test_web_", "test_client_")) or any(
        term in source for source in sources for term in WEB_TERMS
    )


def scan_unit_shard(root, files, fixture_requirements):
    sources = shard_sources(root, files)
    postgres = any(needs_postgres(fixture_requirements, sources(path)) for path in files)
    web = any(needs_web_build(path, sources(path)) for path in files)
    return postgres, web


def requirements(suite, shard, candidate_root, candidate_sha, *, plan_file=None, plan_encoded=None):
    if suite != "unit" or not re.fullmatch(r"[0-9a-fA-F]{40}", candidate_sha):
        return True, True
    try:
        files = shard_files(read_plan(plan_file, plan_encoded), shard, candidate_sha)
        root = candidate_root.resolve(strict=True)
        fixture_requirements = postgres_fixture_requirements(read_source(root, Path("tests/conftest.py")))
        return scan_unit_shard(root, files, fixture_requirements)
    except (OSError, ValueError, EOFError, SyntaxError, RuntimeError, zlib.error):
        return True, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True, choices=("unit", "browser"))
    parser.add_argument("--shard", required=True, type=int)
    parser.add_argument("--candidate-root", required=True, type=Path)
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument("--plan-file")
    parser.add_argument("--plan-encoded")
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    args = parser.parse_args()
    plan_file = Path(args.plan_file) if args.plan_file else None
    postgres, web = requirements(args.suite, args.shard, args.candidate_root, args.candidate_sha,
                                 plan_file=plan_file, plan_encoded=args.plan_encoded)
    result = (f"needs_postgres={str(postgres).lower()}\nneeds_web_build={str(web).lower()}\n"
              f"web_scan_version={WEB_SCAN_VERSION}\n")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as output:
            output.write(result)
    else:
        print(result, end="")


if __name__ == "__main__":
    main()
