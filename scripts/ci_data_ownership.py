"""Check ownership declarations against migration, ORM and backend storage sources in CI."""

import ast
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from packages.contracts.tenancy import CACHE_OWNERS, FILE_OWNERS, ORGANISATION, PLATFORM, TABLE_OWNERS  # noqa: E402


TABLE_OPERATIONS = {"create_table": (0, "table_name"), "rename_table": (1, "new_table_name")}
CREATE_TABLE = re.compile(r'(?:^|;)\s*CREATE\s+(?:(?:TEMP(?:ORARY)?|UNLOGGED)\s+)?TABLE\s+'
                          r'(?:IF\s+NOT\s+EXISTS\s+)?("[^"]+"|\w+)(?:\s*\.\s*("[^"]+"|\w+))?', re.I)
CONTAINERS = {"dict", "OrderedDict", "defaultdict", "WeakKeyDictionary", "WeakValueDictionary", "set", "list", "deque"}
MEMOISERS = {"cache", "lru_cache"}
FILE_WRITERS = {"write_text", "write_bytes", "mkstemp", "mkdtemp", "NamedTemporaryFile"}
WRITE_FLAGS = {"O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC"}


def name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def source_tree(path):
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def migration_tables(versions):
    """Read table names from Alembic without executing or importing a revision."""
    # shortcut: literal Alembic operations and CREATE TABLE statements are discoverable here. Extend the scanner
    # alongside any new DDL idiom. The migrated SQLite fixture also checks the resulting schema.
    tables = {"alembic_version": "Alembic"}
    for path in sorted(versions.glob("*.py")):
        tree = source_tree(path)
        aliases = {item.asname or item.name: item.name for node in tree.body
                   if isinstance(node, ast.ImportFrom) and node.module == "alembic.op" for item in node.names}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                operation = name(node.func)
                if isinstance(node.func, ast.Name):
                    operation = aliases.get(operation, operation)
                if operation not in TABLE_OPERATIONS:
                    continue
                position, keyword = TABLE_OPERATIONS[operation]
                arg = (node.args[position] if len(node.args) > position else
                       next((item.value for item in node.keywords if item.arg == keyword), None))
                if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str) or not arg.value:
                    raise ValueError(f"{path.name}:{node.lineno}: {operation} requires a literal table name for ownership")
                schema = next((item.value for item in node.keywords if item.arg == "schema"), None)
                if schema is not None and (not isinstance(schema, ast.Constant) or
                                           schema.value is not None and not isinstance(schema.value, str)):
                    raise ValueError(f"{path.name}:{node.lineno}: {operation} requires a literal schema for ownership")
                table = f"{schema.value}.{arg.value}" if schema is not None and schema.value else arg.value
                tables.setdefault(table, path.name)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                for match in CREATE_TABLE.finditer(node.value):
                    table = ".".join(part[1:-1] if part.startswith('"') else part.lower()
                                     for part in match.groups() if part is not None)
                    tables.setdefault(table, path.name)
    return tables


def resolves_to_organisation(owner, owners, path=()):
    if owner == ORGANISATION:
        return True
    parents = owner if isinstance(owner, tuple) else (owner,)
    return bool(parents) and all(isinstance(parent, str) and parent in owners and parent not in path
                                 and resolves_to_organisation(owners[parent], owners, (*path, parent))
                                 for parent in parents)


def table_findings(versions, metadata, owners):
    migrated = migration_tables(versions)
    tables = set(migrated) | set(metadata.tables)
    errors = [f"table {table} ({migrated.get(table, 'ORM')}): declare an owner in TABLE_OWNERS"
              for table in sorted(tables - owners.keys())]
    errors.extend(f"table {table}: declared in TABLE_OWNERS but absent from migrations and ORM"
                  for table in sorted(owners.keys() - tables))
    for table_name in sorted(tables & owners.keys()):
        owner = owners[table_name]
        if owner != PLATFORM and not resolves_to_organisation(owner, owners, (table_name,)):
            errors.append(f"table {table_name}: owner {owner!r} must lead to an organisation without a cycle")
            continue
        table = metadata.tables.get(table_name)
        if table is None:
            continue
        required_parents = {fk.column.table.name for fk in table.foreign_keys if not fk.parent.nullable}
        if owner == PLATFORM:
            if {"organisation_id", "department_id"} & set(table.columns.keys()) or any(
                    owners.get(parent) not in (PLATFORM, None) for parent in required_parents):
                errors.append(f"table {table_name}: platform-owned table has organisation scope")
        elif owner == ORGANISATION:
            if table_name != "organisations" and not any(
                    fk.parent.name == "organisation_id" and not fk.parent.nullable and fk.column.table.name == "organisations"
                    for fk in table.foreign_keys):
                errors.append(f"table {table_name}: direct ownership needs a required organisation_id foreign key")
        elif isinstance(owner, tuple):
            if set(owner) - {fk.column.table.name for fk in table.foreign_keys}:
                errors.append(f"table {table_name}: needs foreign keys to all declared parents {owner!r}")
        elif owner not in required_parents:
            errors.append(f"table {table_name}: needs a required foreign key to {owner}")
    return errors


def cache_names(body, scope):
    for node in body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        empty_literal = isinstance(value, ast.Dict) and not value.keys or isinstance(value, ast.List) and not value.elts
        empty_collection = isinstance(value, ast.Call) and name(value.func) in CONTAINERS and (
            not value.args or name(value.func) == "defaultdict")
        if empty_literal or empty_collection:
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            yield from (f"{scope}.{target.id}" for target in targets if isinstance(target, ast.Name))


def writes_file(call):
    function = name(call.func)
    if function in FILE_WRITERS:
        return True
    if function not in {"open", "fdopen"}:
        return False
    modes = [*call.args[:2], *(item.value for item in call.keywords if item.arg == "mode")]
    return any(isinstance(mode, ast.Constant) and isinstance(mode.value, str)
               and set(mode.value) <= set("rwaxbt+") and set(mode.value) & set("wax+") for mode in modes) or any(
                   name(argument) in WRITE_FLAGS for mode in modes for argument in ast.walk(mode))


class FileWriters(ast.NodeVisitor):
    def __init__(self, scope):
        self.scope = scope
        self.writers = set()

    def visit_FunctionDef(self, node):
        parent = self.scope
        self.scope = f"{parent}.{node.name}"
        self.generic_visit(node)
        self.scope = parent

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Call(self, node):
        if writes_file(node):
            self.writers.add(self.scope)
        self.generic_visit(node)


def source_findings(root, table_owners, cache_owners, file_owners):
    # shortcut: backend cache declarations cover module stores, module memoizers and the app factory. File
    # declarations cover the common Python write APIs by function. Review new storage idioms, browser or external
    # stores and format changes inside an existing writer or payload until those boundaries have discoverable registries.
    caches, files = set(), set()
    for directory in ("apps", "packages"):
        for path in sorted((root / directory).rglob("*.py")):
            module = ".".join(path.relative_to(root).with_suffix("").parts)
            tree = source_tree(path)
            caches.update(cache_names(tree.body, module))
            for node in tree.body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                scope = f"{module}.{node.name}"
                if node.name == "create_app":
                    caches.update(cache_names(node.body, scope))
                if any(name(decorator.func if isinstance(decorator, ast.Call) else decorator) in MEMOISERS
                       for decorator in node.decorator_list):
                    caches.add(scope)
            writers = FileWriters(module)
            writers.visit(tree)
            files.update(writers.writers)
    errors = []
    for kind, found, owners in (("cache", caches, cache_owners), ("file writer", files, file_owners)):
        errors.extend(f"{kind} {item}: declare an owner" for item in sorted(found - owners.keys()))
        errors.extend(f"{kind} {item}: declared but absent from source" for item in sorted(owners.keys() - found))
        for item in sorted(found & owners.keys()):
            owner = owners[item]
            if owner not in (PLATFORM, ORGANISATION) and not (
                    isinstance(owner, str) and owner in table_owners):
                errors.append(f"{kind} {item}: owner {owner!r} must be platform, organisation or a declared table")
    return errors


def main():
    from apps.api.models import Base

    errors = table_findings(ROOT / "migrations" / "versions", Base.metadata, TABLE_OWNERS)
    errors.extend(source_findings(ROOT, TABLE_OWNERS, CACHE_OWNERS, FILE_OWNERS))
    if errors:
        print("Data ownership check failed:\n" + "\n".join(errors), file=sys.stderr)
        return 1
    print(f"Data ownership declarations cover {len(TABLE_OWNERS)} tables, {len(CACHE_OWNERS)} caches "
          f"and {len(FILE_OWNERS)} file writers")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
