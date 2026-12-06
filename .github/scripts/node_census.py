"""Compare target-base and candidate collection; no unlisted in-file disappearance."""
import ast
from copy import copy
import json
import hashlib
import os
from pathlib import Path
from latest_reports import earlier_reports, planned_shards, producing_attempt


def ledger_additions(before_raw,after_raw):
    """Preliminary structural exception; final census must prove every new node disappeared."""
    if before_raw is None or after_raw is None:return None
    def unique(pairs):
        data={}
        for key,value in pairs:
            if key in data:raise ValueError('Duplicate node-ledger field')
            data[key]=value
        return data
    try:
        before=json.loads(before_raw,object_pairs_hook=unique)
        after=json.loads(after_raw,object_pairs_hook=unique)
        if (set(before)!=set(after) or set(after)!={'schema','removed','removed_nodes'}
                or before['schema']!=2 or after['schema']!=2 or before['removed']!=after['removed']):return None
        # Existing node metadata cannot change or be deleted.
        removed_nodes(json.dumps(before),lambda n:bool(n))
        removed_nodes(json.dumps(after),lambda n:bool(n))
        old={row['node']:row for row in before['removed_nodes']}
        new={row['node']:row for row in after['removed_nodes']}
        if any(new.get(n)!=row for n,row in old.items()):return None
        added=set(new)-set(old)
        return added if added else None
    except (ValueError,KeyError,TypeError):return None


def allowed_removals(before_raw,after_raw,before,after,valid_node):
    if before_raw is None:
        accepted = added = removed_nodes(after_raw, valid_node)
    else:
        if after_raw == before_raw:
            return removed_nodes(before_raw, valid_node)
        added = ledger_additions(before_raw, after_raw)
        accepted = removed_nodes(after_raw, valid_node) if added is not None else set()
    if added is None or not added<=set(before)-set(after):
        raise ValueError('Candidate removal ledger may only add nodes this PR actually removes')
    return accepted


def removed_nodes(raw, valid_node):
    data=json.loads(raw)
    if data.get("schema")==1 and set(data)=={"schema","removed"}:
        return set()
    if data.get("schema")!=2 or set(data)!={"schema","removed","removed_nodes"} or not isinstance(data["removed_nodes"],list):
        raise ValueError("Node-level removed-tests ledger is invalid")
    nodes=[]
    for row in data["removed_nodes"]:
        if (set(row)!={"node","owner","reason"} or not isinstance(row["node"],str) or not valid_node(row["node"])
                or any(not isinstance(row[k],str) or not row[k].strip() for k in ("owner","reason"))):
            raise ValueError("Removed node needs exact identity, owner and reason")
        nodes.append(row["node"])
    if nodes!=sorted(set(nodes)):
        raise ValueError("Removed node entries must be sorted and distinct")
    return set(nodes)


def function_nodes(nodes):
    functions = {}
    for node in nodes:
        function, marker, case = node.partition("[")
        functions.setdefault(function, set()).add(marker + case)
    return functions


def rename_groups(functions, other):
    groups = {}
    for function, suffixes in functions.items():
        if function not in other:
            signature = (function.rsplit("::", 1)[0], frozenset(suffixes))
            groups.setdefault(signature, []).append(function)
    return groups


def declaration(module, function):
    _, *names = function.split("::")
    body = module.body
    for name in names[:-1]:
        classes = [node for node in body if isinstance(node, ast.ClassDef) and node.name == name]
        if len(classes) != 1:
            return None
        body = classes[0].body
    definitions = [node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and node.name == names[-1]]
    return definitions[0] if len(definitions) == 1 else None


def pytest_call(node, name):
    return isinstance(node, ast.Call) and ast.unparse(node.func) == name


def explicit_labels(function, *, normalize=True, literal_only=True):
    """Read a literal parametrization and remove only its display labels from the AST."""
    matches = [node for node in function.decorator_list if pytest_call(node, "pytest.mark.parametrize")]
    if len(matches) != 1:
        return None
    decorator = matches[0]
    if (len(decorator.args) != 2 or len(decorator.keywords) > 1
            or any(kw.arg != "ids" for kw in decorator.keywords)):
        return None
    names, cases = decorator.args
    parameters = ast.literal_eval(names)
    if not isinstance(parameters, str) or not isinstance(cases, (ast.List, ast.Tuple)):
        return None
    parameters = tuple(name.strip() for name in parameters.split(",") if name.strip())
    if not parameters:
        return None
    ids = ast.literal_eval(decorator.keywords[0].value) if decorator.keywords else [None] * len(cases.elts)
    if not isinstance(ids, (list, tuple)) or len(ids) != len(cases.elts):
        return None
    labels = []
    for case, label in zip(cases.elts, ids):
        if pytest_call(case, "pytest.param"):
            if len(case.keywords) > 1 or any(kw.arg != "id" for kw in case.keywords):
                return None
            row = case.args
            if case.keywords:
                override = ast.literal_eval(case.keywords[0].value)
                if override is not None:
                    label = override
                if normalize:
                    case.keywords = []
        elif len(parameters) == 1:
            row = [case]
        elif isinstance(case, (ast.List, ast.Tuple)):
            row = case.elts
        else:
            return None
        if len(row) != len(parameters):
            return None
        if label is None or literal_only:
            literals = [ast.literal_eval(value) for value in row]
        if label is None:
            if any(type(value) not in (str, bool, int, float, complex, type(None)) for value in literals):
                return None
            label = "-".join(str(value) for value in literals)
        if not isinstance(label, str) or not label.isascii() or not label.isprintable() or "\\" in label:
            return None
        labels.append(label)
    if len(set(labels)) != len(labels):
        return None
    if normalize:
        decorator.keywords = []
    return parameters, labels


def standalone_module(module):
    """Restrict automatic proof to plain assertions over direct, literal inputs."""
    expressions = (ast.Assert, ast.Constant, ast.Name, ast.Load, ast.Compare, ast.cmpop,
                   ast.BoolOp, ast.boolop, ast.UnaryOp, ast.unaryop, ast.BinOp, ast.operator,
                   ast.Call, ast.Tuple, ast.List, ast.Dict, ast.Set, ast.Subscript, ast.Slice)
    for statement in module.body:
        if isinstance(statement, ast.Import) and ast.unparse(statement) == "import pytest":
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str):
            continue
        if not isinstance(statement, ast.FunctionDef) or not statement.name.startswith("test_"):
            return False
        args = statement.args
        if args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults:
            return False
        if (statement.returns is not None or getattr(statement, "type_params", ())
                or any(arg.annotation is not None for arg in args.args)):
            return False
        parameters = ()
        if statement.decorator_list:
            if len(statement.decorator_list) != 1:
                return False
            table = explicit_labels(statement, normalize=False)
            if table is None:
                return False
            parameters, _ = table
        if tuple(arg.arg for arg in args.args) != parameters or not all(isinstance(node, ast.Assert) for node in statement.body):
            return False
        for item in statement.body:
            for node in ast.walk(item):
                if not isinstance(node, expressions):
                    return False
                if isinstance(node, ast.Name) and node.id not in (*parameters, "len"):
                    return False
                if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name) or node.func.id != "len"):
                    return False
    return True


def declaration_groups(module, names):
    groups = {}
    for name in names:
        definition = declaration(module, name)
        if definition is not None:
            normalized = copy(definition)
            normalized.name = ""
            groups.setdefault(ast.dump(normalized), []).append((name, definition))
    return groups


def relabelled_nodes(name, base_def, head_def, old_cases, new_cases, canonical):
    if base_def is None or head_def is None:
        return {}, False
    base_table = explicit_labels(base_def, literal_only=False)
    head_table = explicit_labels(head_def, literal_only=False)
    if base_table is None or head_table is None or ast.dump(base_def) != ast.dump(head_def):
        return {}, False
    _, base_labels = base_table
    _, head_labels = head_table
    base_nodes = [canonical(f"{name}[{label}]") for label in base_labels]
    head_nodes = [canonical(f"{name}[{label}]") for label in head_labels]
    if (set(base_nodes) != {name + case for case in old_cases}
            or set(head_nodes) != {name + case for case in new_cases}):
        return {}, False
    changed = {left: right for left, right in zip(base_nodes, head_nodes) if left != right}
    if (changed.keys() != set(base_nodes) - set(head_nodes)
            or set(changed.values()) != set(head_nodes) - set(base_nodes)):
        return {}, False
    # The collection hook derives PostgreSQL marks from this ID token.
    same_marks = all(("postgresql" in left.split("-")) == ("postgresql" in right.split("-"))
                     for left, right in zip(base_labels, head_labels))
    return changed, same_marks


def source_renames(before, after, read_sources, canonical):
    """Find continuing identities and the subset eligible for automatic approval."""
    if not (before - after and after - before):
        return {}, {}
    old, new = function_nodes(before), function_nodes(after)
    old_groups, new_groups = rename_groups(old, new), rename_groups(new, old)
    declaration_candidates, label_candidates = {}, {}
    for signature in old_groups.keys() & new_groups.keys():
        scope, suffixes = signature
        path = scope.split("::", 1)[0]
        declaration_candidates.setdefault(path, []).append((old_groups[signature], new_groups[signature], suffixes))
    for name in old.keys() & new.keys():
        if len(old[name]) == len(new[name]) and old[name] != new[name]:
            label_candidates.setdefault(name.split("::", 1)[0], []).append(name)

    possible, proven = {}, {}
    for path in declaration_candidates.keys() | label_candidates.keys():
        base_source, head_source = read_sources(path)
        if base_source is None or head_source is None:
            continue
        try:
            base_module, head_module = ast.parse(base_source), ast.parse(head_source)
            standalone = False
            if path.count("/") == 1:
                try:
                    standalone = standalone_module(base_module) and standalone_module(head_module)
                except (SyntaxError, TypeError, ValueError, RecursionError):
                    pass  # Nonliteral inputs do not support automatic proof.

            renames = {}
            for base_names, head_names, suffixes in declaration_candidates.get(path, ()):
                base_defs = declaration_groups(base_module, base_names)
                head_defs = declaration_groups(head_module, head_names)
                for shape in base_defs.keys() & head_defs.keys():
                    if len(base_defs[shape]) != 1 or len(head_defs[shape]) != 1:
                        continue
                    (previous, base_def), = base_defs[shape]
                    (current, head_def), = head_defs[shape]
                    if standalone and suffixes != {""}:
                        table = explicit_labels(base_def, normalize=False)
                        standalone = table is not None and (
                            {canonical(f"{previous}[{label}]") for label in table[1]} ==
                            {previous + suffix for suffix in suffixes})
                    base_def.name = head_def.name
                    renames.update((previous + suffix, current + suffix) for suffix in suffixes)
            for name in label_candidates.get(path, ()):
                try:
                    changed, same_marks = relabelled_nodes(name, declaration(base_module, name),
                                                           declaration(head_module, name),
                                                           old[name], new[name], canonical)
                except (SyntaxError, TypeError, ValueError, RecursionError):
                    standalone = False
                    continue
                renames.update(changed)
                standalone = standalone and same_marks

            # Other edits can prevent proof without turning a continuing declaration into a retirement.
            possible.update(renames)
            if standalone and renames and ast.dump(base_module) == ast.dump(head_module):
                proven.update(renames)
        except (SyntaxError, TypeError, ValueError, RecursionError):
            continue
    return possible, proven


def compare(before, after, allowed, *, renames=None, approved_renames=None):
    """Compare collected nodes and enforce rename approval when supplied."""
    if not before or not after:
        raise ValueError("Complete base/head node census is missing")
    before,after=set(before),set(after)
    added,removed=after-before,before-after
    renames = renames or {}
    renamed=[]
    for old_node,new_node in renames.items():
        removed.remove(old_node)
        added.remove(new_node)
        renamed.append(new_node)  # A renamed identity may contain a retired label.
    unlisted = removed - set(allowed)
    # Report genuine retirements before unresolved rename approvals.
    if not unlisted and approved_renames is not None:
        unlisted = renames.keys() - approved_renames.keys()
    if unlisted:
        raise ValueError("Unlisted disappeared nodes: "+", ".join(sorted(unlisted)))
    summary="collect=+"+str(len(added))+"/-"+str(len(removed))
    if renamed:
        summary+=" (renamed="+str(len(renamed))+")"
    return {"added":sorted(added),"removed":sorted(removed),"renamed":sorted(renamed),"tier2":sorted(removed),
            "summary":summary,
            "label_request":"changes what the checks run on" if removed else None}


def base_nodes(plan,reports,base_sha,run_id,attempt,canonical,expected_files,*,receipts=()):
    expected=planned_shards(plan)
    seen=set();runs={r:set() for r in plan["replicas"]};files={r:[] for r in plan["replicas"]}
    census = (path.with_name("base-census.json") for path in receipts) if receipts else reports.rglob("base-census.json")
    for path in census:
        root = reports if path.is_relative_to(reports) else earlier_reports(reports)
        data=json.loads(path.read_bytes())
        receipt=json.loads((path.parent/"shard-receipt.json").read_bytes())
        if receipt.get("base_census_sha256")!=hashlib.sha256(path.read_bytes()).hexdigest():
            raise ValueError("Base node census digest differs from the shard receipt")
        identity=(data["suite"],data["shard"],data["replica"])
        if (identity not in expected or identity in seen or data["base_sha"]!=base_sha
                or data["head_sha"]!=plan["sha"] or data["run_id"]!=run_id
                or data["run_attempt"]!=producing_attempt(root,path,identity,attempt)
                or not isinstance(data["nodes"],list) or len(data["nodes"])!=len(set(data["nodes"]))):
            raise ValueError("Base node census binding/completeness differs")
        seen.add(identity)
        if any(p not in expected_files or p.rsplit('/',1)[-1].startswith('test_browser')!=(data["suite"]=="browser") for p in data["files"]):
            raise ValueError("Base census file universe/suite differs")
        files[data["replica"]].extend(data["files"])
        if any(n.split('::')[0] not in data["files"] for n in data["nodes"]):
            raise ValueError("Base node lies outside its trusted file selection")
        nodes={canonical(n) for n in data["nodes"]}
        if runs[data["replica"]]&nodes:
            raise ValueError("Base node occurs in multiple shards")
        runs[data["replica"]].update(nodes)
    if (seen!=expected or len({tuple(sorted(nodes)) for nodes in runs.values()})!=1
            or any(sorted(values)!=sorted(expected_files) for values in files.values())):
        raise ValueError("Missing or inconsistent full base collection")
    return runs[plan["replicas"][0]]


def emit(result,output):
    output.mkdir(parents=True,exist_ok=True)
    (output/"node-census.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
    print(result["summary"])
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as stream:
            stream.write(result["summary"]+"\n")
            for kind in ("added","removed","renamed"):
                for node in result[kind]:stream.write("- "+kind+": "+json.dumps(node)+"\n")
