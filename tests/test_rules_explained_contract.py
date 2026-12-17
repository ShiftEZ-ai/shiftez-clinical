"""Focused contracts for the department-wide Why projection."""

import re
from copy import deepcopy
from datetime import date, timedelta
from urllib.parse import urlencode

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import CAPABILITIES, DEPARTMENT_EXPLAINED_RULE_ID_LIMIT, PERMISSIONS, ROLE_NAMES
from packages.domain.rule_explainer import explain_rules, rule_set_fingerprint
from .governance_support import identity
from .test_rule_catalogue_api import approve, line, propose
from .test_rule_catalogue_conflicts import lines_for


def test_rules_page_capability_is_within_rules_read():
    assert set(CAPABILITIES['ui.rules']) <= set(PERMISSIONS['rules.read'])
    assert set(CAPABILITIES['ui.rules']) <= set(ROLE_NAMES)
    assert set(PERMISSIONS['rules.read']) <= set(ROLE_NAMES)


def test_department_explained_reads_use_rules_read_permission(h):
    for role in ROLE_NAMES:
        if role not in h.seed['identities']:
            identity(h, role, [role])
        for scope in ('', '&rule_ids='):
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
    workspace = h.shift(h.workspace('Why department sessions', day, end_day), start=f'{day}T08:00:00+02:00',
                        end=f'{day}T10:00:00+02:00', people=[person])['workspace']
    h.shift(workspace, start=f'{day}T11:00:00+02:00', end=f'{day}T13:00:00+02:00', people=[person])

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
    assert len(fingerprint[0]) == 64 and fingerprint[1] == 0
    assert fingerprint == rule_set_fingerprint(source, day, [second, {**first, 'line_ids': ['y', 'x']}])
    for change in ({'rule_id': 'c'}, {'revision': 3}, {'level': 'advisory'}, {'line_ids': ['x']}):
        assert fingerprint != rule_set_fingerprint(source, day, [{**first, **change}, second])
    assert fingerprint != rule_set_fingerprint(source, day + timedelta(days=1), [first, second])


def test_rule_set_fingerprint_tracks_approved_person_exceptions_on_its_day():
    source = {'kind': 'live'}
    day = date(2026, 11, 11)
    rule = {'rule_id': 'a', 'revision': 2, 'level': 'mandatory', 'line_ids': []}
    policy = {'id': 'a', 'revision': 2, 'definition': {
        'rule': {'kind': 'max_duties'}, 'exception_allowed': True}}
    data = {'organisation': {'timezone': 'UTC'}, 'policies': [policy], 'exceptions': []}
    proposal = {'id': 'b', 'policy_id': 'a', 'policy_revision': 2, 'person_id': 'c',
                'starts_on': day.isoformat(), 'ends_on': (day + timedelta(days=1)).isoformat(),
                'status': 'proposed', 'revision': 1}
    without = rule_set_fingerprint(source, day, [rule], data=data)
    assert without == rule_set_fingerprint(source, day, [rule], data={**data, 'exceptions': [proposal]})

    approved = {**proposal, 'status': 'approved', 'revision': 2}
    active = rule_set_fingerprint(source, day, [rule], data={**data, 'exceptions': [approved]})
    assert active[0] != without[0] and active[1:] == (1, {'a': ['b']})
    assert active == rule_set_fingerprint(source, day, [rule], data={**data, 'exceptions': [dict(approved)]})
    changed = {**approved, 'revision': 3}
    assert active[0] != rule_set_fingerprint(source, day, [rule], data={**data, 'exceptions': [changed]})[0]
    for exception in ({**approved, 'status': 'ended', 'revision': 3},
                      {**approved, 'policy_revision': 1},
                      {**approved, 'ends_on': day.isoformat()},
                      {**approved, 'starts_on': approved['ends_on']}):
        assert without == rule_set_fingerprint(source, day, [rule], data={**data, 'exceptions': [exception]})
    for definition in ({'rule': {'kind': 'min_rest'}, 'exception_allowed': True},
                       {**policy['definition'], 'exception_allowed': False}):
        excluded = {**data, 'policies': [{**policy, 'definition': definition}], 'exceptions': [approved]}
        assert without == rule_set_fingerprint(source, day, [rule], data=excluded)

    other = {**approved, 'id': 'd'}
    both = rule_set_fingerprint(source, day, [rule], data={**data, 'exceptions': [other, approved]})
    assert both[1:] == (2, {'a': ['b', 'd']})
    assert both == rule_set_fingerprint(source, day, [rule], data={**data, 'exceptions': [approved, other]})
    assert rule_set_fingerprint(source, day, [], data={**data, 'exceptions': [approved]})[1] == 0


def test_explained_rule_pack_counts_live_and_captured_person_exceptions(h):
    day = '2026-10-04'
    policy = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, exception=True)
    proposal = h.command('coordinator', 'exception.create', {
        'policy_id': policy['id'], 'person_id': h.seed['people'][0], 'starts_on': day,
        'ends_on': '2026-10-05', 'reason': 'Synthetic person exception',
    })['record']
    query = f'/api/rules-explained?at={day}&rule_ids={policy["id"]}'
    before = h.get('coordinator', query)
    assert before['person_exception_count'] == 0
    assert before['rules'][0]['person_exception_ids'] == []
    approval = h.command('approver', 'exception.approve', {'reason': 'Independent review'},
                         proposal['id'], proposal['revision'])['record']
    live = h.get('coordinator', query)
    assert live['person_exception_count'] == 1
    assert live['rules'][0]['person_exception_ids'] == [approval['id']]
    assert live['fingerprint'] != before['fingerprint']
    draft = h.workspace('Captured person exception')
    draft_query = f'{query}&workspace_id={draft["id"]}'
    captured = h.get('coordinator', draft_query)
    assert captured['person_exception_count'] == 1
    assert captured['rules'][0]['person_exception_ids'] == [approval['id']]
    h.command('approver', 'exception.end', {'reason': 'Synthetic exception ended'}, approval['id'], approval['revision'])
    ended = h.get('coordinator', query)
    assert ended['person_exception_count'] == 0
    assert ended['rules'][0]['person_exception_ids'] == []
    assert ended['fingerprint'] == before['fingerprint']
    assert h.get('coordinator', draft_query) == captured


def test_scoped_rule_id_from_another_department_matches_an_empty_scope(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        other = m.Department(organisation_id=department.organisation_id, name='Other department')
        db.add(other)
        db.flush()
        policy = m.Policy(department_id=other.id, name='Other duty limit', kind='max_duties',
                          starts_on=date(2020, 1, 1), status='active', owner='Test', source='Test',
                          definition={'rule': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, 'scope': {}},
                          created_by=h.seed['identities']['coordinator'])
        db.add(policy)
        db.flush()
        foreign_id = policy.id

    query = '/api/rules-explained?at=2026-10-04&rule_ids='
    empty = h.get('coordinator', query)
    assert empty['rules'] == empty['conflicts'] == []
    assert h.get('coordinator', query + foreign_id) == empty


def test_a_later_converted_revision_of_a_merged_legacy_safety_source_changes_the_rule_set(h):
    """Two legacy safety rules merged into one catalogue rule are read, and hashed, as their rebuilt sources: each by
    its own id at the source revision the conversion bound. Converting a later source revision changes the rule set.
    Controls: converting alone leaves the rule set as it was, and the rules read account for all of it."""
    from .test_rule_catalogue_v2_api import proposed

    everyone = h.policy({'kind': 'min_rest', 'hours': 11})
    scoped = h.policy({'kind': 'min_rest', 'hours': 12}, {'conditions': {'match': 'all', 'conditions': [
        {'field': 'location_ids', 'op': 'any', 'values': [h.seed['locations'][0]]}]}})
    sources = {everyone['id'], scoped['id']}

    def convert():
        change = proposed(h)
        record = h.command('approver', 'rule.catalogue.activate', {'reason': 'Synthetic conversion review'},
                           change['id'], change['revision'])['record']
        bindings = [b for b in record['plan']['bindings'] if b['source_policy_id'] in sources]
        assert {b['source_policy_id'] for b in bindings} == sources
        # Both safety rules merge into one catalogue rule.
        [target] = {d['id'] for b in bindings for d in b['destinations'] if d['kind'] == 'policy'}
        return record, target, {b['source_policy_id']: b['source_revision'] for b in bindings}

    def rule_set(day):
        read = h.get('coordinator', f'/api/rules-explained?at={day}')
        assert rule_set_fingerprint({'kind': 'live'}, date.fromisoformat(day), read['rules'])[0] == read['fingerprint']
        return read, {r['rule_id']: r['revision'] for r in read['rules'] if r['rule_id'] in sources}

    day = h.get('coordinator', '/api/rules-explained')['at']
    legacy, _ = rule_set(day)
    first, target, bound = convert()
    converted, revisions = rule_set(day)
    assert revisions == bound and target not in {r['rule_id'] for r in converted['rules']}
    assert all(r['safety'] for r in converted['rules'] if r['rule_id'] in sources)
    assert converted['fingerprint'] == legacy['fingerprint']

    h.command('approver', 'rule.catalogue.undo', {'reason': 'Synthetic conversion undo'}, first['id'], first['revision'])
    restored, _ = rule_set(day)
    _, later_target, later = convert()
    assert later_target != target and all(later[source] > bound[source] for source in sources), (bound, later)
    after, revisions = rule_set(day)
    assert revisions == later
    assert after['fingerprint'] != converted['fingerprint']
    assert after['fingerprint'] == restored['fingerprint']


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


def test_department_people_table_lists_people_only_under_ranks_held_that_day(h):
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    person = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        former = m.Category(department_id=h.seed['department_id'], name='Synthetic former rank', starts_on=date(2020, 1, 1))
        db.add(former)
        db.flush()
        db.add(m.Membership(department_id=h.seed['department_id'], person_id=person, category_id=former.id,
                            starts_on=date(2020, 1, 1), ends_on=date(2021, 1, 1)))
        former_id = former.id
    approve(h, propose(h, 'duties_per_week', [
        line(numbers={'max': {'value': 5, 'level': 'mandatory'}}, who={'conditions': [{'field': 'person_ids', 'values': [person]}]}),
    ])['record'])
    rows = h.get('coordinator', f'/api/rules-explained?at={day}')['people_table']['rows']
    assert {former_id, h.seed['category']} <= {row['id'] for row in rows if row['kind'] == 'rank'}
    assert [row['rank_id'] for row in rows if row['kind'] == 'person' and row['id'] == person] == [h.seed['category']]


def test_department_explained_reads_no_retired_rule_versions(h):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    day = h.get('coordinator', '/api/rules/catalogue')['day']
    current = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Policy(department_id=h.seed['department_id'], kind='max_duties', name=f'Synthetic retired version {i}',
            definition={'rule': {'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, 'scope': {}, 'severity': 'mandatory'},
            starts_on=date(2021, 1, 1), ends_on=date(2026, 1, 1), status='retired', active=False, owner='Synthetic owner',
            source='Synthetic history', created_by=h.seed['identities']['coordinator']) for i in range(50))
    loaded = []

    def row(_session, instance):
        if isinstance(instance, m.Policy):
            loaded.append(instance.status)

    event.listen(Session, 'loaded_as_persistent', row)
    try:
        result = h.get('coordinator', f'/api/rules-explained?at={day}')
    finally:
        event.remove(Session, 'loaded_as_persistent', row)
    assert current['id'] in {rule['rule_id'] for rule in result['rules']}
    assert loaded and 'retired' not in loaded


def test_department_people_table_cell_keeps_overtime_place_and_window_qualifiers(h):
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    person = h.seed['people'][0]
    service = h.seed['services'][0]
    end_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    h.shift(h.workspace('Qualified workload cell', day, end_day), start=f'{day}T08:00:00+02:00',
            end=f'{day}T10:00:00+02:00', service=0, people=[person])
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
    day = '2026-11-11'  # Wednesday in the department's Etc/GMT-2 timezone.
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
                        start='2026-11-11T08:00:00+02:00', end='2026-11-11T12:00:00+02:00')['workspace']
    result = explain_rules(h.snapshot(workspace))
    sentence = next(rule['summary_sentence'] for rule in result['rules'] if rule['rule_id'] == policy['id'])
    assert '11 November 2026–12 November 2026, every day' in sentence


@pytest.mark.parametrize(('rota', 'dates'), [
    (False, '4 October 2026–10 October 2026'),
    (True, '6 October 2026–8 October 2026'),
], ids=['department', 'workspace'])
def test_explained_overtime_offer_cap(h, rota, dates):
    person_id = h.seed['people'][0]
    service_id = h.seed['services'][0]
    source = line(starts_on='2026-10-04', ends_on='2026-10-11', numbers={'apply': {'level': 'medium'}},
                  where={'conditions': [{'field': 'service_ids', 'values': [service_id]}]})
    pending = h.command('coordinator', 'person.overtime.propose', {
        'kind': 'overtime_offer', 'catalogue_id': 'overtime_offers', 'person_id': person_id,
        'line': source, 'overtime_duty_cap': 6, 'reason': 'Synthetic dated overtime offer',
    })['fact']
    approved = h.command('approver', 'person.overtime.activate', {'reason': 'Independent synthetic decision'},
                         pending['id'], pending['revision'])['fact']
    assert approved['status'] == 'active'

    workspace = h.workspace('Dated overtime cap', '2026-10-06', '2026-10-09')
    snapshot = h.snapshot(workspace)
    [cap] = [policy for policy in snapshot['policies'] if policy.get('_overtime_cap_fact_id') == approved['id']]
    path = (f'/api/workspaces/{workspace["id"]}/rules-explained' if rota
            else '/api/rules-explained?at=2026-10-07')
    rules = {row['rule_id']: row for row in h.get('coordinator', path)['rules']}
    row = rules[cap['id']]
    assert row['unexplained'] is False
    assert row['level'] == 'mandatory'
    assert row['line_ids'] == rules[approved['id']]['line_ids'] == [source['id']]
    assert rules[approved['id']]['level'] == 'advisory'
    assert dates in row['summary_sentence']
    assert snapshot['people'][person_id]['display_name'] in row['summary_sentence']
    assert snapshot['services'][service_id]['name'] in row['summary_sentence']
    for prose in (row['summary_sentence'], row['summary_short']):
        assert 'at most 6 overtime duties' in prose
        assert not re.search(r'\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b', prose, re.IGNORECASE)

    if rota:
        [sentence] = row['sentences']
        assert sentence['level'] == 'mandatory' and sentence['weight'] is None
        assert sentence['source_line_ids'] == [source['id']]
        assert dates in sentence['when']
        assert 'at most 6 overtime duties, until 10 Oct' in sentence['cell']
        before = deepcopy(snapshot)
        explained = next(rule for rule in explain_rules(snapshot)['rules'] if rule['rule_id'] == cap['id'])
        assert explained == row
        assert snapshot == before


def test_existing_why_stale_revision_still_fails_closed(h):
    created = h.shift(h.workspace('Why stale input'), people=[h.seed['people'][0]])
    stale = dict(created['workspace'])
    shift_id = h.detail(stale)['shifts'][0]['id']
    current = h.detail(stale)['workspace']
    h.shift(current, people=[h.seed['people'][0]])
    response = h.client('coordinator').post('/api/planner/why', json={
        'workspace_id': stale['id'], 'expected_revision': stale['revision'], 'shift_ids': [shift_id]})
    assert response.status_code == 409


def test_workspace_rules_explained_isolates_person_bindings_and_uses_display_policies_for_conflicts(h):
    from apps.api.services import rule_catalogue
    from packages.domain.rule_lines import catalogue_display_policies

    day = h.get('coordinator', '/api/rules/catalogue')['day']
    end_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    a, b = h.seed['people'][0], h.seed['people'][1]
    lines = [
        line(numbers={'min': {'value': 11}}),
        line(who={'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]}, numbers={'min': {'value': 8}}),
        line(who={'conditions': [{'field': 'person_ids', 'values': [a]}]}, numbers={'min': {'value': 12}}),
    ]
    policy = approve(h, propose(h, 'rest_between_duties', lines)['record'])
    workspace = h.shift(h.workspace('Binding tenancy', day, end_day),
                        start=f'{day}T08:00:00+02:00', end=f'{day}T10:00:00+02:00', people=[a, b])['workspace']

    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        other = m.Department(organisation_id=department.organisation_id, name='Other binding department')
        db.add(other)
        db.flush()
        other_cat = m.Category(department_id=other.id, name='Other rank', short_code='OB', starts_on=date(2020, 1, 1))
        db.add(other_cat)
        db.flush()
        outsider = m.Person(organisation_id=department.organisation_id, display_name='Dr Outsider', active=True)
        db.add(outsider)
        db.flush()
        db.add(m.Membership(department_id=other.id, person_id=outsider.id, category_id=other_cat.id,
                            starts_on=date(2020, 1, 1)))
        db.flush()
        outsider_id, sibling_id = outsider.id, other.id

    reply = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained')
    row = next(item for item in reply['rules'] if item['rule_id'] == policy['id'])
    assert outsider_id not in row['person_bindings']
    assert row['person_bindings'][a]['number'] == 'at least 12 hours of rest between duties'
    assert row['person_bindings'][b]['number'] == 'at least 11 hours of rest between duties'

    # Reconstructed safety lines merged by catalogue_display_policies must also be seen by explained_conflicts.
    snap = h.snapshot(workspace)
    source_id = '00000000-0000-4000-8000-000000000777'
    reconstructed = {
        'id': source_id, 'name': 'Legacy rest', 'department_id': h.seed['department_id'],
        'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None,
        'definition': {'rule': {'kind': 'min_rest', 'hours': 11}, 'scope': {}, 'severity': 'mandatory'},
        '_v2_source_lines': {0: lines[0]},
    }
    edited = {**next(p for p in snap['policies'] if p['id'] == policy['id'])}
    edited['definition'] = {**edited['definition'], 'rule': {
        **edited['definition']['rule'], 'id': 'duty_spacing', 'catalogue_version': 2, 'lines': [lines[1]]}}
    binding = {'source_policy_id': source_id, 'source_catalogue_id': 'rest_between_duties',
               'destinations': [{'kind': 'policy', 'id': edited['id'], 'line_id': lines[0]['id'], 'source_line_index': 0}]}
    sibling = {**edited, 'id': '00000000-0000-4000-8000-000000000778', 'department_id': sibling_id}
    combined = {**snap, 'policies': [reconstructed, edited, sibling], 'source_bindings': [binding]}
    projected = {p['id']: p['definition']['rule']['lines'] for p in catalogue_display_policies(combined['policies'], combined)}
    assert len(projected[edited['id']]) == 2
    assert projected[sibling['id']] == [lines[1]]
    conflicts = rule_catalogue.explained_conflicts(combined)
    assert any(c['rule_ids'] == [edited['id'], edited['id']] and set(c['line_ids']) == {lines[0]['id'], lines[1]['id']}
               for c in conflicts)
