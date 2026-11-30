"""Join hosted browser inventory, actions and source evidence of result checks."""
import argparse
import ast
from collections import defaultdict
import json
from pathlib import Path


# Files claimed by a journey, by exact suffix after test_browser_. Shared and audit files can stay unmapped.
JOURNEYS = {
    'J1 People': 'people_forms people_inline people_merged people_row_menu person_record staff_import staff_onboarding',
    'J2 Requests': 'requests edit_requests rotation_leave_save swap_give swap_limits swap_typed_steps',
    'J3 Rules': 'rule_catalogue_journey rule_catalogue_details rule_exceptions rule_lines_db rules_database rules_in_planner',
    'J4 Manual schedule': 'manual_supervision_journey planner planner_redo postgres_editing schedule_flows recurring_sessions',
    'J5 Auto-schedule': 'autoschedule autoschedule_live autoschedule_review autoschedule_state autoschedule_stop cp_sat new_rota_autoschedule',
    'J6 Review': 'audit_impact_review operator_form_review rule_proposal_diff score_review',
    'J7 Approval': 'approval_strip governance governance_undo operator_governance_actions scheduling_fact_approvals self_approval',
    'J8 Publication/export/calendar': 'published_absence_journey published_changes published_summary schedule_export export_display release_chain',
    'J9 Fairness/insights': 'fairness fairness_dashboard fairness_plateau insights_errors insights_versions score',
    'J10 Preferences': 'wishes wish_restore settings_view_undo',
    'J11 Sign-in and access': 'access_page accounts final_signin_presentation login session_shell sign_out signin',
}

SURFACE = ('page', 'tab', 'role', 'width')
CONTROL = ('control_role', 'name', 'region', 'panel')
LOCAL_TAB = ('group', 'name', 'region', 'panel')
ACTIONS = {'click', 'dblclick', 'fill', 'check', 'uncheck', 'tap', 'press', 'press_sequentially', 'type',
           'select_option', 'save_dialog', 'pick', 'fill_sign_in', 'sign_in_with_form'}


def key(row, fields):
    return tuple(row[field] for field in fields)


def call_name(call):
    function = call.func
    return function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else ''


def names(expression):
    return {node.id for node in ast.walk(expression) if isinstance(node, ast.Name)}


class ResultChecks(ast.NodeVisitor):
    """Recognise asserted reads in source order. Keep the line that a reviewer can verify."""
    # shortcut: checks reached only through an opaque helper need source review until the helper has a recognised contract.
    def __init__(self):
        self.acted = False
        self.reloaded = False
        self.reads = {}
        self.downloads = set()
        self.checks = {}

    def read_kinds(self, expression):
        kinds = set().union(*(self.reads.get(name, set()) for name in names(expression)))
        for call in (node for node in ast.walk(expression) if isinstance(node, ast.Call)):
            method = call_name(call)
            receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
            paths = [node.value for arg in call.args for node in ast.walk(arg)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str)]
            if method in {'get', 'committed'} and (any(path.startswith('/api/') for path in paths)
                    or isinstance(receiver, ast.Name) and receiver.id == 'h'):
                kinds.add('published rota' if any(path.startswith('/api/publications') for path in paths) else 'API read')
            if isinstance(receiver, ast.Name) and receiver.id in {'db', 'session', 'conn'} and method in {
                    'get', 'query', 'scalar', 'scalars', 'execute'}:
                if method != 'execute' or any(path.lstrip().upper().startswith('SELECT ') for path in paths) or any(
                        isinstance(node, ast.Call) and call_name(node) == 'select' for node in ast.walk(call)):
                    kinds.add('database read')
            if method in {'read', 'read_text', 'read_bytes', 'open', 'load', 'reader', 'DictReader'} and names(call) & self.downloads:
                kinds.add('download contents')
        return kinds

    def checked(self, expression, line, reload_read=False):
        if self.acted:
            kinds = self.read_kinds(expression)
            if self.reloaded and reload_read:
                kinds.add('reload and read')
            for kind in kinds:
                self.checks.setdefault(kind, line)

    def visit_Call(self, call):
        self.generic_visit(call)
        method = call_name(call)
        if method in ACTIONS:
            self.acted = True
            self.reloaded = False
            self.reads.clear()
        elif self.acted and method in {'reload', 'reload_view'}:
            self.reloaded = True
        elif method.startswith(('to_', 'not_to_')) and isinstance(call.func, ast.Attribute):
            target = call.func.value
            if isinstance(target, ast.Call) and call_name(target) == 'expect':
                self.checked(call, call.lineno, reload_read=method.removeprefix('not_') not in {'to_have_url', 'to_have_title'})
        elif self.acted and method == 'save_as' and names(call.func) & self.downloads:
            self.downloads.update(name for arg in call.args for name in names(arg))

    def visit_Assign(self, statement):
        self.visit(statement.value)
        kinds = self.read_kinds(statement.value) if self.acted else set()
        if self.reloaded and any(isinstance(node, ast.Call) and call_name(node) in {
                'inner_text', 'text_content', 'input_value', 'get_attribute', 'evaluate', 'count'} for node in ast.walk(statement.value)):
            kinds.add('reload and read')
        for target in statement.targets:
            for name in names(target):
                self.reads[name] = kinds
                if names(statement.value) & self.downloads:
                    self.downloads.add(name)

    def visit_With(self, statement):
        for item in statement.items:
            self.visit(item.context_expr)
            if item.optional_vars and isinstance(item.context_expr, ast.Call) and (
                    call_name(item.context_expr) == 'expect_download' or self.read_kinds(item.context_expr) == {'download contents'}):
                self.downloads.update(names(item.optional_vars))
        for child in statement.body:
            self.visit(child)

    def visit_Assert(self, statement):
        self.checked(statement.test, statement.lineno, reload_read=any(
            isinstance(node, ast.Call) and call_name(node) in {'inner_text', 'text_content', 'input_value', 'get_attribute', 'evaluate', 'count'}
            for node in ast.walk(statement.test)))

    def visit_FunctionDef(self, statement):
        pass  # A local helper definition is not an executed read.


def result_checks(source):
    checks = []
    for test in ast.walk(ast.parse(source)):
        if not isinstance(test, ast.FunctionDef) or not test.name.startswith('test_'):
            continue
        inspector = ResultChecks()
        for statement in test.body:
            inspector.visit(statement)
        checks.extend({'test': test.name, 'kind': kind, 'line': line} for kind, line in sorted(inspector.checks.items()))
    return checks


def join(records, sources):
    controls, screens, local_tabs = set(), set(), set()
    pressed, visited, tabs_visited = defaultdict(set), defaultdict(set), defaultdict(set)
    for record in records:
        node = record['node']
        for row in record['inventory']:
            surface = key(row, SURFACE)
            screens.add(surface)
            controls.update(surface + key(control, CONTROL) for control in row['controls'])
            local_tabs.update(surface + key(tab, LOCAL_TAB) for tab in row['tabs'])
        for row in record['actions']:
            pressed[key(row, SURFACE + CONTROL)].add(node)
        for row in record['visits']:
            surface = key(row, SURFACE)
            visited[surface].add(node)
            for tab in row['tabs']:
                tabs_visited[surface + key(tab, LOCAL_TAB)].add(node)
    if not controls or not pressed or not visited:
        raise ValueError('The inventory, action records and visit records are all required')

    pages = {}
    for surface in sorted(screens):
        page = pages.setdefault(surface[0], {'controls': [], 'screens': [], 'local_tabs': []})
        page['screens'].append({**dict(zip(SURFACE, surface)), 'tests': sorted(visited[surface])})
    for item in sorted(local_tabs):
        pages[item[0]]['local_tabs'].append({**dict(zip(SURFACE + LOCAL_TAB, item)), 'tests': sorted(tabs_visited[item])})
    for item in sorted(controls):
        tests = sorted(pressed[item])
        pages[item[0]]['controls'].append({**dict(zip(SURFACE + CONTROL, item)), 'covered': bool(tests), 'tests': tests})
    for page in pages.values():
        page['counts'] = {'covered': sum(control['covered'] for control in page['controls']), 'total': len(page['controls'])}
    claimed = defaultdict(list)
    for journey, suffixes in JOURNEYS.items():
        for suffix in suffixes.split():
            claimed[f'tests/test_browser_{suffix}.py'].append(journey)
    files = {}
    for filename, source in sorted(sources.items()):
        checks = result_checks(source)
        files[filename] = {'journeys': claimed[filename], 'checks_result': bool(checks), 'result_checks': checks}
    return {'counts': {field: sum(page['counts'][field] for page in pages.values()) for field in ('covered', 'total')},
            'pages': pages, 'test_files': files, 'unmapped_test_files': [file for file in files if not files[file]['journeys']],
            'unopened_screens': [row for page in pages.values() for row in page['screens'] if not row['tests']],
            'unopened_tabs': [row for page in pages.values() for row in page['local_tabs'] if not row['tests']]}


def markdown(report):
    def row(*cells):
        return '| ' + ' | '.join(str(cell).replace('|', '&#124;').replace('\n', ' ') for cell in cells) + ' |'

    counts = report['counts']
    lines = ['# Browser coverage', '', f"{counts['covered']} of {counts['total']} controls exercised.", '',
             'Control identity uses the exact accessible name within a screen, panel and popup for the role and width.',
             'The JSON records recognized result checks and their source locations, unopened screens and tabs, and files without a journey.']
    for name, page in report['pages'].items():
        counts = page['counts']
        lines.extend(['', f"## {name} ({counts['covered']}/{counts['total']})", '',
                      row('Role', 'Width', 'Tab', 'Panel', 'Popup', 'Control role', 'Name', 'Coverage', 'Tests'),
                      row(*(['---'] * 9))])
        for control in page['controls']:
            lines.append(row(control['role'], control['width'], control['tab'], control['panel'], control['region'],
                             control['control_role'], control['name'], 'Covered' if control['covered'] else 'Not covered',
                             ', '.join(control['tests'])))
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reports', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--head')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sources = {path.relative_to(root).as_posix(): path.read_text(encoding='utf-8-sig')
               for path in (root / 'tests').rglob('test_browser*.py')}
    report = join((json.loads(path.read_bytes()) for path in sorted(args.reports.rglob('ui-coverage/*.json'))), sources)
    if args.head:
        report['head'] = args.head
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / 'coverage.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    (args.output / 'coverage.md').write_text(markdown(report), encoding='utf-8')
    print(f"Browser coverage: {report['counts']['covered']}/{report['counts']['total']} controls exercised")


if __name__ == '__main__':
    main()
