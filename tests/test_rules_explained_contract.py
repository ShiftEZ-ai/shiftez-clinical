"""Focused contracts for the department-wide Why projection."""

from datetime import date, timedelta
from urllib.parse import urlencode

import pytest

from packages.contracts.schemas import CAPABILITIES, DEPARTMENT_EXPLAINED_RULE_ID_LIMIT, PERMISSIONS, ROLE_NAMES
from packages.domain.rule_explainer import explain_rules, rule_set_fingerprint
from .governance_support import identity
from .test_rule_catalogue_api import approve, line, propose
from .test_rule_catalogue_conflicts import lines_for


def test_rules_page_capability_is_within_rules_read():
    assert set(CAPABILITIES['ui.rules']) <= set(PERMISSIONS['rules.read'])
    assert set(CAPABILITIES['ui.rules']) <= set(ROLE_NAMES)
    assert set(PERMISSIONS['rules.read']) <= set(ROLE_NAMES)


@pytest.mark.parametrize('scope', ['', '&rule_ids='])
def test_department_explained_reads_use_rules_read_permission(h, scope):
    for role in ROLE_NAMES:
        if role not in h.seed['identities']:
            identity(h, role, [role])
        h.get(role, f'/api/rules-explained?group_by=question{scope}',
              status=200 if role in PERMISSIONS['rules.read'] else 403)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_department_explained_groups_legacy_rule_by_its_workload_question(h):
    policy = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    result = h.get('coordinator', '/api/rules-explained?group_by=question')
    row = next(rule for rule in result['rules'] if rule['rule_id'] == policy['id'])

    assert row['question_group'] == 'workload_group'
    assert row['revision'] == policy['revision']
    assert row['unexplained'] is False
    assert 'at most 5 duties a week' in row['summary_sentence']
    assert 'a week' in row['summary_short']


@pytest.mark.parametrize('safety', [False, True], ids=['equal-tier', 'safety'])
def test_department_explained_conflicts_are_server_bound_and_reached(h, safety):
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    person = h.seed['people'][0]
    lines = [
        line(numbers={'max': {'value': 4, 'level': 'mandatory'}}),
        line(numbers={'max': {'value': 3, 'level': 'mandatory'}}, who={'conditions': [{'field': 'person_ids', 'values': [person]}]}),
    ]
    if safety:
        catalogue_id, lines = lines_for(h, 'safety cap weaker')
        expected = [1, 2]
    else:
        catalogue_id, equal_tier = lines_for(h, 'tag and rank')
        lines += equal_tier
        expected = [3, 4]
    proposal = propose(h, catalogue_id, lines)
    if not safety:
        assert any(lines[1]['id'] in item['winner_ids'] for item in proposal['check']['overlaps'])
    policy = approve(h, proposal['record'])
    end_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    workspace = h.shift(h.workspace('Why department sessions', day, end_day), start=f'{day}T08:00:00+03:00',
                        end=f'{day}T10:00:00+03:00', people=[person])['workspace']
    h.shift(workspace, start=f'{day}T11:00:00+03:00', end=f'{day}T13:00:00+03:00', people=[person])

    first = h.get('coordinator', f'/api/rules-explained?group_by=question&at={day}')
    second = h.get('coordinator', f'/api/rules-explained?group_by=question&at={day}')
    assert first == second
    assert first['status'] is None
    [conflict] = [item for item in first['conflicts'] if policy['id'] in item['rule_ids']]
    assert len(conflict['line_ids']) == len(conflict['rule_ids']) == len(conflict['line_refs']) == 2
    assert conflict['line_refs'] == expected
    assert conflict['line_ids'] == [lines[n - 1]['id'] for n in expected]
    assert conflict['reach']['sessions_count'] == 2
    assert all(isinstance(value, int) and value >= 1 for value in conflict['line_refs'])

    path = f'/api/rules-explained?at={day}'
    rule_id = policy['id']
    scoped = h.get('coordinator', f'{path}&rule_ids={rule_id}')
    assert scoped['rules'] == [row for row in first['rules'] if row['rule_id'] == rule_id]
    assert scoped['conflicts'] == [conflict]
    assert scoped['people_table'] is None
    draft_path = f'{path}&workspace_id={workspace["id"]}'
    captured = h.get('coordinator', f'{draft_path}&rule_ids={rule_id}')
    assert captured['conflicts'] == [conflict]
    for source in (path, draft_path):
        excluded = h.get('coordinator', f'{source}&rule_ids=')
        assert excluded['rules'] == excluded['conflicts'] == []
        assert excluded['fingerprint'] != scoped['fingerprint']


def test_department_explained_bounds_and_validates_scope(h):
    path = '/api/rules-explained?'
    rule_ids = [h.seed['people'][0]] * DEPARTMENT_EXPLAINED_RULE_ID_LIMIT
    query = urlencode({'rule_ids': rule_ids}, doseq=True)
    result = h.get('coordinator', path + query)
    assert result['rules'] == result['conflicts'] == []
    h.get('coordinator', path + query + '&rule_ids=' + rule_ids[0], status=422)
    h.get('coordinator', path + 'rule_ids=invalid', status=422)


def test_rule_set_fingerprint_tracks_rule_content_and_ignores_display_order():
    source = {'kind': 'live'}
    day = date(2026, 11, 11)
    first = {'rule_id': 'a', 'revision': 2, 'level': 'mandatory', 'line_ids': ['x', 'y']}
    second = {'rule_id': 'b', 'revision': 3, 'level': 'advisory', 'line_ids': ['z']}
    fingerprint = rule_set_fingerprint(source, day, [first, second])
    assert len(fingerprint) == 64
    assert fingerprint == rule_set_fingerprint(source, day, [second, {**first, 'line_ids': ['y', 'x']}])
    for change in ({'rule_id': 'c'}, {'revision': 3}, {'level': 'advisory'}, {'line_ids': ['x']}):
        assert fingerprint != rule_set_fingerprint(source, day, [{**first, **change}, second])
    assert fingerprint != rule_set_fingerprint(source, day + timedelta(days=1), [first, second])


def test_explained_conflicts_are_unchanged_when_held_reach_is_skipped(h, monkeypatch):
    from apps.api.services import rule_catalogue
    from packages.domain.time import local_midnight

    day = date.fromisoformat(h.get('coordinator', '/api/rules/catalogue')['day'])
    end = day + timedelta(days=1)
    person = h.seed['people'][0]
    _, (ranked, tagged) = lines_for(h, 'tag and rank')
    weekly = {'max_duties': {'window': 'week'}}
    anchor = line(numbers={'max': {'value': 5}}, settings=weekly)
    broad_safety = line(numbers={'apply': {}}, settings={'restriction': {}})
    own_safety = line(numbers={'apply': {}}, settings={'restriction': {}},
                      who={'conditions': [{'field': 'person_ids', 'values': [person]}]})
    lines = [anchor, {**ranked, 'settings': weekly}, {**tagged, 'settings': weekly}, broad_safety, own_safety]
    proposal = propose(h, 'workload_limit', lines, catalogue_version=2)
    policy = approve(h, proposal['record'])
    data = {**h.snapshot(h.workspace('Conflict reach parity', day.isoformat(), end.isoformat())), 'policies': [policy]}
    zone = data['organisation']['timezone']
    a, b = local_midnight(day, zone), local_midnight(end, zone)
    rows = rule_catalogue._tagged(data, [policy])
    reach = rule_catalogue._reach

    would, held = reach(data, rows, a, b)
    assert person in would[anchor['id']] and person not in held[anchor['id']]
    assert reach(data, rows, a, b, include_held=False) == (would, {})
    conflicts = rule_catalogue.explained_conflicts(data)
    assert [conflict['line_ids'] for conflict in conflicts] == [
        [ranked['id'], tagged['id']], [broad_safety['id'], own_safety['id']]]

    def with_held(data, rows, a, b, *, include_held):
        assert include_held is False
        return reach(data, rows, a, b)

    monkeypatch.setattr(rule_catalogue, '_reach', with_held)
    assert rule_catalogue.explained_conflicts(data) == conflicts


def test_department_people_table_is_null_without_person_workload_rules_and_is_private(h):
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    empty = h.get('coordinator', f'/api/rules-explained?at={day}')
    assert empty['people_table'] is None
    assert h.get('staff', f'/api/rules-explained?at={day}', status=403)['error']['code'] == 'FORBIDDEN'


def test_department_people_table_uses_server_line_identity_and_omits_inherited_cells(h):
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    person = h.seed['people'][0]
    policy = propose(h, 'duties_per_week', [
        line(numbers={'max': {'value': 5, 'level': 'mandatory'}}, who={'conditions': [{'field': 'person_ids', 'values': [person]}]}),
    ])
    approve(h, policy['record'])
    result = h.get('coordinator', f'/api/rules-explained?at={day}')
    table = result['people_table']
    assert table and table['columns']
    assert {row['kind'] for row in table['rows']} >= {'everyone', 'rank'}
    person_row = next(row for row in table['rows'] if row['kind'] == 'person' and row['id'] == person)
    assert person_row['cells']
    assert all('line_id' in cell for cell in person_row['cells'].values())
    assert len([row for row in table['rows'] if row['kind'] == 'person']) == 1
    assert all(row['kind'] != 'person' or row['cells'] for row in table['rows'])


def test_department_people_table_cell_keeps_overtime_place_and_window_qualifiers(h):
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    person = h.seed['people'][0]
    service = h.seed['services'][0]
    end_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    h.shift(h.workspace('Qualified workload cell', day, end_day), start=f'{day}T08:00:00+03:00',
            end=f'{day}T10:00:00+03:00', service=0, people=[person])
    source = line(where={'conditions': [{'field': 'service_ids', 'values': [service]}]},
                  numbers={'max': {'value': 2, 'level': 'mandatory'}},
                  settings={'block_quota': {'metric': 'duties', 'overtime': 'only',
                                             'window_alignment': 'calendar_month',
                                             'starts_on': day, 'ends_on': '2027-01-01'}})
    policy = approve(h, propose(h, 'duties_per_month', [source])['record'])
    result = h.get('coordinator', f'/api/rules-explained?at={day}')
    cells = [cell for row in result['people_table']['rows'] for cell in row['cells'].values()
             if cell.get('line_id') == source['id']]
    assert cells
    cell = cells[0]
    assert cell['rule_id'] == policy['id'] and cell['kind'] == 'line' and cell['qualified']
    assert h.seed['services'][0] and 'overtime' in cell['cell'].lower() and 'until 31 Dec' in cell['cell']
    assert any(action['action'] == 'open_rule' and action['enabled'] for action in cell['actions'])
    assert any('overtime' in column['label'].lower() for column in result['people_table']['columns'])


def test_department_explained_uses_rule_dates_and_own_weekday(h):
    day = '2026-11-11'  # Wednesday in the department's Asia/Riyadh timezone.
    undated = approve(h, propose(h, 'duties_per_week', [line(numbers={'max': {'value': 5}})])['record'])
    dated = approve(h, propose(h, 'duties_per_month', [line(
        starts_on='2026-11-10', ends_on='2026-11-15', weekdays=[2], start_time='23:30', end_time='01:30',
        numbers={'max': {'value': 4}})])['record'])

    result = h.get('coordinator', f'/api/rules-explained?group_by=question&at={day}')
    undated_sentence = next(rule['summary_sentence'] for rule in result['rules'] if rule['rule_id'] == undated['id'])
    dated_sentence = next(rule['summary_sentence'] for rule in result['rules'] if rule['rule_id'] == dated['id'])
    assert '2026' not in undated_sentence
    assert 'Wednesday' not in undated_sentence
    assert '10 November 2026–14 November 2026, Wednesday, 23:30–01:30' in dated_sentence


def test_rota_explainer_keeps_clipped_workspace_dates(h):
    policy = approve(h, propose(h, 'duties_per_week', [line(
        starts_on='2026-11-10', ends_on='2026-11-15', numbers={'max': {'value': 4}})])['record'])
    workspace = h.shift(h.workspace('Clipped rule dates', '2026-11-11', '2026-11-13'),
                        start='2026-11-11T08:00:00+03:00', end='2026-11-11T12:00:00+03:00')['workspace']
    result = explain_rules(h.snapshot(workspace))
    sentence = next(rule['summary_sentence'] for rule in result['rules'] if rule['rule_id'] == policy['id'])
    assert '11 November 2026–12 November 2026, every day' in sentence


def test_existing_why_stale_revision_still_fails_closed(h):
    created = h.shift(h.workspace('Why stale input'), people=[h.seed['people'][0]])
    stale = dict(created['workspace'])
    shift_id = h.detail(stale)['shifts'][0]['id']
    current = h.detail(stale)['workspace']
    h.shift(current, people=[h.seed['people'][0]])
    response = h.client('coordinator').post('/api/planner/why', json={
        'workspace_id': stale['id'], 'expected_revision': stale['revision'], 'shift_ids': [shift_id]})
    assert response.status_code == 409
