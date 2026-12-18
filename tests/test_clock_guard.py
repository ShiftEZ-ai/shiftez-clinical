"""Date guard: the app, its domain code and the tests read one clock, packages/domain/time.now, which the tests pin
(tests/conftest.py TEST_NOW) so fixtures with fixed dates never drift into the past as real days pass. Reading the
machine clock directly (datetime.now, date.today, datetime.utcnow) fails here; a line that must use it (e.g. a
third-party library that checks against the machine clock) says so with "real clock" in a comment.
"""
import ast
from collections import Counter
import re
from pathlib import Path
from unicodedata import normalize

import pytest

ROOT = Path(__file__).resolve().parents[1]
MACHINE_CLOCK = re.compile(r"\bdatetime\.(now|utcnow|today)\(|\bdate\.today\(")
SEAM = ROOT / "packages" / "domain" / "time.py"

# Unauthenticated readiness age and worker retry dates only. Remove allowances with their patches;
# exact counts make the baseline shrink rather than leave permission to reintroduce a removed patch.
MODEL_CLOCK_EXCEPTIONS = {
    ('test_readiness.py', 'test_only_service_readiness_requires_a_recent_worker_using_the_deployment_threshold'): 1,
    ('test_worker_outbox.py', 'test_batch_failure_isolated_and_retry_due_time_respected_postgres'): 1,
}


def model_now_patches(source, tree=None):
    found = []
    normalized = source if source.isascii() else normalize('NFKC', source)
    if 'setattr' not in normalized:
        return found
    if tree is None:
        tree = ast.parse(source)
    functions = []
    patches = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node)
        if not isinstance(node, ast.Call) or not node.args:
            continue
        if not ((isinstance(node.func, ast.Attribute) and node.func.attr == 'setattr')
                or (isinstance(node.func, ast.Name) and node.func.id == 'setattr')):
            continue
        target = ast.unparse(node.args[0])
        field = node.args[1] if len(node.args) > 1 else None
        if ((target.split('.')[-1] in ('m', 'models') and isinstance(field, ast.Constant) and field.value == 'now')
                or (isinstance(node.args[0], ast.Constant) and node.args[0].value == 'apps.api.models.now')):
            patches.append(node)
    for node in patches:
        parents = [function for function in functions if function.lineno <= node.lineno <= function.end_lineno]
        tests = [function for function in parents if function.name.startswith('test_')]
        function = min(tests or parents, key=lambda function: function.lineno).name if parents else '<module>'
        found.append((function, node.lineno))
    return found


@pytest.mark.parametrize('source,forbidden', [
    ('monkeypatch.setattr(m, "now", clock)', True),
    ("patch.setattr(models, 'now', clock)", True),
    ('monkeypatch.setattr(feedback.m, "now", clock)', True),
    ('monkeypatch.setattr("apps.api.models.now", clock)', True),
    ('setattr(models, "now", clock)', True),
    ('monkeypatch.setattr(m, "clock_now", clock)', False),
    ('monkeypatch.setattr(auth, "now", clock)', False),
    ('freeze_clock(monkeypatch, moment)', False),
])
def test_partial_clock_guard_recognises_direct_and_string_patches(source, forbidden):
    assert bool(model_now_patches(source)) is forbidden


def scan_clock_file(path):
    source = path.read_text(encoding='utf-8')
    normalized = source if source.isascii() else normalize('NFKC', source)
    check_patches = path != ROOT / 'tests' / 'clock_support.py' and 'setattr' in normalized
    check_instants = any(method in normalized for method in PAGE_CLOCK_INSTANTS)
    if not check_patches and not check_instants:
        return path, [], []
    tree = ast.parse(source)
    patches = model_now_patches(source, tree) if check_patches else []
    instants = millisecond_clock_instants(source, tree) if check_instants else []
    return path, patches, instants


def clock_results(scans):
    patches = Counter()
    instants = {}
    for path, matches, lines in scans:
        patches.update((path.relative_to(ROOT / 'tests').as_posix(), function) for function, _ in matches)
        if lines:
            instants[path] = lines
    return patches, [f"{path.relative_to(ROOT).as_posix()}:{number}"
                     for path in sorted(instants) for number in instants[path]]


@pytest.fixture(scope='module')
def clock_findings():
    return clock_results(map(scan_clock_file, (ROOT / 'tests').rglob('*.py')))


def test_api_tests_freeze_the_shared_clock_instead_of_replacing_models_now(clock_findings):
    found, _ = clock_findings
    assert dict(found) == MODEL_CLOCK_EXCEPTIONS, (
        'Use tests.clock_support.freeze_clock for new patches; remove allowances when a legacy patch is removed. '
        f'Unexpected patches: {dict(found - Counter(MODEL_CLOCK_EXCEPTIONS))}; '
        f'stale allowances: {dict(Counter(MODEL_CLOCK_EXCEPTIONS) - found)}')


@pytest.mark.parametrize('change', ['new_test', 'new_helper', 'removed_patch', 'reintroduced_patch'])
def test_model_clock_allowlist_is_a_shrinking_ratchet(tmp_path, monkeypatch, change):
    folder = tmp_path / 'tests'
    folder.mkdir()
    path = folder / 'clock_cases.py'

    def check_patches():
        scans = map(scan_clock_file, folder.rglob('*.py'))
        test_api_tests_freeze_the_shared_clock_instead_of_replacing_models_now(clock_results(scans))

    original = 'def test_legacy():\n    monkeypatch.setattr(m, "now", clock)\n'
    path.write_text(original, encoding='utf-8')
    monkeypatch.setitem(globals(), 'ROOT', tmp_path)
    monkeypatch.setitem(globals(), 'MODEL_CLOCK_EXCEPTIONS', {('clock_cases.py', 'test_legacy'): 1})
    check_patches()
    if change == 'new_test':
        path.write_text(original + original.replace('test_legacy', 'test_new'), encoding='utf-8')
    elif change == 'new_helper':
        nested = folder / 'nested'
        nested.mkdir()
        (nested / 'clock_support.py').write_text(original, encoding='utf-8')
    elif change == 'removed_patch':
        path.write_text('def test_legacy():\n    pass\n', encoding='utf-8')
    else:
        monkeypatch.setitem(globals(), 'MODEL_CLOCK_EXCEPTIONS', {})
    with pytest.raises(AssertionError, match='Use tests.clock_support.freeze_clock'):
        check_patches()


def test_everything_reads_the_one_clock():
    found = []
    # Operational scripts (backups, releases, evidence) stamp the machine time on purpose; the seed script does not.
    paths = [p for folder in ("apps", "packages", "tests") for p in (ROOT / folder).rglob("*.py")] + [ROOT / "scripts" / "manage.py"]
    for path in paths:
        if path in (SEAM, Path(__file__).resolve()):
            continue
        source = path.read_text(encoding="utf-8")
        if 'datetime.' not in source and 'date.today(' not in source:
            continue
        for number, line in enumerate(source.splitlines(), 1):
            if MACHINE_CLOCK.search(line) and "real clock" not in line:
                found.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    assert not found, "Read packages.domain.time.now() (apps.api.models.now) instead of the machine clock:\n" + "\n".join(found)


# Playwright for Python reads a bare number given to these clock calls as seconds (playwright/_impl/_clock.py
# parse_time), while the page's Date.now() is milliseconds. run_for and fast_forward take milliseconds and are not listed.
PAGE_CLOCK_INSTANTS = {'pause_at', 'set_system_time', 'set_fixed_time', 'install'}


def millisecond_clock_instants(source, tree=None):
    """Lines that pass a number built from the page's Date.now() to a Playwright clock call that takes an instant."""
    found = []
    identifiers = source if source.isascii() else normalize('NFKC', source)
    if not any(method in identifiers for method in PAGE_CLOCK_INSTANTS):
        return found
    if tree is None:
        tree = ast.parse(source)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in PAGE_CLOCK_INSTANTS
                and ast.unparse(node.func.value).split('.')[-1] == 'clock'):
            continue
        instants = [keyword.value for keyword in node.keywords if keyword.arg == 'time']
        if node.func.attr != 'install':
            instants += node.args
        found += [node.lineno for instant in instants if page_milliseconds(instant)]
    return found


def page_milliseconds(expression):
    """A number read from the page's Date.now(), alone or in arithmetic; a value converted to a date is not one."""
    if isinstance(expression, ast.BinOp):
        return page_milliseconds(expression.left) or page_milliseconds(expression.right)
    if isinstance(expression, ast.UnaryOp):
        return page_milliseconds(expression.operand)
    if not (isinstance(expression, ast.Call) and isinstance(expression.func, ast.Attribute)
            and expression.func.attr == 'evaluate' and expression.args and isinstance(expression.args[0], ast.Constant)):
        return False
    script = str(expression.args[0].value)
    return 'Date.now()' in script and 'new Date' not in script and 'toISOString' not in script


@pytest.mark.parametrize('source,forbidden', [
    ("page.clock.pause_at(page.evaluate('Date.now()') + 1000)", True),
    ('page.clock.set_system_time(page.evaluate("Date.now()") + 180_000)', True),
    ("context.clock.set_fixed_time(page.evaluate('Date.now() + 5000'))", True),
    ("page.clock.install(time=page.evaluate('Date.now()'))", True),
    ("page.clock.pause_at(page.evaluate('new Date(Date.now() + 1000).toISOString()'))", False),
    ("page.clock.pause_at(-1000 + page.evaluate('Date.now()'))", True),
    ("page.clock.pause_at(page.evaluate('new Date(Date.now() + 1000)'))", False),
    ("page.clock.install(time=datetime.fromtimestamp(page.evaluate('Date.now()') / 1000, timezone.utc))", False),
    ("clock = datetime.fromtimestamp(page.evaluate('Date.now()') / 1000, timezone.utc)", False),
    ("page.clock.run_for(page.evaluate('Date.now()'))", False),
    ('fake.install(page)', False),
])
def test_page_clock_guard_recognises_millisecond_instants(source, forbidden):
    assert bool(millisecond_clock_instants(source)) is forbidden


def test_page_clock_instants_are_dates_not_page_milliseconds(clock_findings):
    _, found = clock_findings
    assert not found, ('Playwright reads a number as seconds, so Date.now() milliseconds move the page clock tens of thousands of '
                       "years ahead. Pass a date instead, e.g. page.evaluate('new Date(Date.now() + 1000).toISOString()'):\n"
                       + '\n'.join(found))
