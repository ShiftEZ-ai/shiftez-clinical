from datetime import date
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity


def other_department_people(db, organisation, *names):
    dept = m.Department(organisation_id=organisation, name='Other department')
    people = [m.Person(organisation_id=organisation, display_name=name) for name in names]
    db.add_all([dept, *people])
    db.flush()
    rank = m.Category(department_id=dept.id, name='Other rank', starts_on=date(2020, 1, 1))
    db.add(rank)
    db.flush()
    db.add_all([m.Membership(department_id=dept.id, category_id=rank.id, person_id=person.id,
                             starts_on=rank.starts_on) for person in people])
    return dept.id, *(person.id for person in people)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_people_picker_uses_acting_department_dates_and_explicit_org_sharing(h):
    dept, org, rank = (h.seed[key] for key in ('department_id', 'organisation_id', 'category'))
    rota = h.workspace()
    path = f"/api/people-picker?workspace_id={rota['id']}"
    invite = '/api/people-picker'
    me = h.get('admin', '/api/me')
    assert me['organisation']['share_people_between_departments'] is False
    with transaction(h.app.state.engine, write=True) as db:
        other, shared, duplicate, namesake, no_break, remote_twin, composed, decomposed = other_department_people(
            db, org, 'Fictional Discovery', 'Synthetic Same Profile', 'Synthetic  Same Profile', 'Synthetic\u00a0Same Profile',
            'Synthetic Local Namesake', 'Synthetic Caf\u00e9', 'Synthetic Cafe\u0301')
        foreign = m.Organisation(name='Other organisation')
        db.add(foreign)
        db.flush()
        _, foreign_person = other_department_people(db, foreign.id, 'Fictional Discovery Abroad')
        dated = m.Person(organisation_id=org, display_name='Fictional Dated')
        ended = m.Person(organisation_id=org, display_name='Fictional Ended')
        inactive = m.Person(organisation_id=org, display_name='Fictional Inactive', active=False,
                            inactive_from=date(2026, 10, 6))
        withdrawn = m.Person(organisation_id=org, display_name='Fictional Withdrawn')
        local_twin = m.Person(organisation_id=org, display_name='Synthetic Local Namesake')
        db.add_all([dated, ended, inactive, withdrawn, local_twin])
        db.flush()
        db.add_all([
            m.Membership(department_id=dept, category_id=rank, person_id=dated.id, starts_on=date(2026, 10, 6)),
            m.Membership(department_id=dept, category_id=rank, person_id=ended.id,
                         starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 6)),
            m.Membership(department_id=dept, category_id=rank, person_id=inactive.id, starts_on=date(2020, 1, 1)),
            m.Membership(department_id=dept, category_id=rank, person_id=withdrawn.id,
                         starts_on=date(2020, 1, 1), withdrawn=True),
            m.Membership(department_id=dept, category_id=rank, person_id=local_twin.id, starts_on=date(2020, 1, 1)),
        ])
        later, expires, leaves, removed = dated.id, ended.id, inactive.id, withdrawn.id
        local = local_twin.id
    identity(h, 'other-coordinator', ['coordinator'], department=other)

    def ids(value, *, search=False):
        fields = {'id', 'name', 'ambiguous'} if search else {'id', 'name'}
        assert all(set(row) == fields for row in value['people'])
        return {row['id'] for row in value['people']}

    seed = {*h.seed['people'], local}
    assert ids(h.get('coordinator', path + '&day=2026-10-05')) == seed | {expires, leaves}
    assert ids(h.get('coordinator', path + '&day=2026-10-06')) == seed | {later}
    assert ids(h.get('admin', invite)) == seed | {leaves}
    assert not ids(h.get('admin', invite + '?q=Discovery'))
    h.get('staff', path + '&day=2026-10-06', status=403)
    h.get('coordinator', invite, status=403)
    h.get('other-coordinator', path + '&day=2026-10-06', status=404)
    h.get('coordinator', path + '&day=2026-10-11', status=422)

    settings = {'department_name': me['department']['name'], 'department_revision': me['department']['revision'],
                'organisation_name': me['organisation']['name'], 'timezone': me['organisation']['timezone'],
                'week_start': me['organisation']['week_start'], 'share_people_between_departments': True,
                'reason': 'Enable discovery for a synthetic organisation'}
    revision = me['organisation']['revision']
    denied = h.command('admin', 'department.settings', settings, dept, revision, status=403)
    assert denied['error']['code'] == 'ORGANISATION_ADMIN_REQUIRED'
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=other, role='admin',
                             starts_on=date(2020, 1, 1)))
    saved = h.command('admin', 'department.settings', settings, dept, revision)
    assert saved['organisation']['share_people_between_departments'] is True
    assert saved['previous']['share_people_between_departments'] is False
    assert ids(h.get('admin', invite)) == seed | {leaves}
    assert ids(h.get('admin', invite + '?' + urlencode({'q': '\u00a0'}))) == seed | {leaves}
    assert h.get('admin', invite + '?q=Di')['people'] == [
        {'id': shared, 'name': 'Fictional Discovery', 'ambiguous': False}]
    for query in ('D', ' D\u00a0', 'e\u0301', 'D d', 'd\u00a0D d', 'e\u0301 \u00e9'):
        short = h.get('admin', invite + '?' + urlencode({'q': query}))
        assert short == {'people': [], 'sharing': True, 'has_more': False}
    assert ids(h.get('coordinator', path + '&day=2026-10-06&q=Fictional'), search=True) == {shared}
    expected = {duplicate: 'Synthetic Same Profile', namesake: 'Synthetic  Same Profile',
                no_break: 'Synthetic\u00a0Same Profile'}
    for query in ('Same Profile', 'Same\u00a0Profile'):
        shown = {}
        for offset in range(len(expected)):
            result = h.get('admin', invite + '?' + urlencode({'q': query, 'limit': 1, 'offset': offset}))
            [person] = result['people']
            assert person['ambiguous'] is True
            shown[person['id']] = person['name']
            assert result['has_more'] is (offset < len(expected) - 1)
        assert shown == expected
    for spelling in ('Caf', 'Caf\u00e9', 'Cafe\u0301'):
        results = h.get('admin', invite + '?' + urlencode({'q': spelling}))['people']
        assert {person['id']: person['ambiguous'] for person in results} == {composed: True, decomposed: True}
    assert h.get('admin', invite + '?q=Local%20Namesake')['people'] == [
        {'id': remote_twin, 'name': 'Synthetic Local Namesake', 'ambiguous': True}]
    assert not ids(h.get('coordinator', path + '&day=2026-10-06&q=%25'))
    assert not {foreign_person, removed} & ids(h.get('coordinator', path + '&day=2026-10-06'))
    restored = h.command('admin', 'department.settings', {**saved['previous'], 'reason': 'Undo sharing'},
                         dept, saved['organisation']['revision'])
    assert restored['organisation']['share_people_between_departments'] is False
    assert not ids(h.get('admin', invite + '?q=Discovery'))


def test_session_picker_names_only_the_people_already_saved_on_that_session(h):
    rota = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    shift = h.detail(rota)['shifts'][0]
    with transaction(h.app.state.engine, write=True) as db:
        _, former_supervisor = other_department_people(db, h.seed['organisation_id'], 'Synthetic Saved Supervisor')
        assignment = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == shift['id']))
        assignment.supervisor_person_id = former_supervisor
        expected_name = db.get(m.Person, assignment.person_id).display_name
        membership = db.scalar(select(m.Membership).where(m.Membership.person_id == former_supervisor))
        membership.ends_on = date(2026, 10, 5)
    path = f"/api/people-picker?workspace_id={rota['id']}&day=2026-10-05"
    bare = h.get('coordinator', path)
    assert 'saved_people' not in bare
    response = h.client('coordinator').get(f"{path}&shift_id={shift['id']}")
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'private, no-store'
    choices = response.json()
    assert former_supervisor not in {row['id'] for row in choices['people']}
    assert choices['saved_people'] == {h.seed['people'][0]: expected_name,
                                      former_supervisor: 'Synthetic Saved Supervisor'}
    different = h.workspace('Another rota')
    denied = h.get('coordinator',
        f"/api/people-picker?workspace_id={different['id']}&day=2026-10-05&shift_id={shift['id']}", status=404)
    assert denied['error']['code'] == 'NOT_FOUND'


@pytest.fixture
def shared_session_people(h):
    with transaction(h.app.state.engine, write=True) as db:
        org_id = h.seed['organisation_id']
        _, person, supervisor, ambiguous, _ = other_department_people(db, org_id,
            'Synthetic Shared Member', 'Synthetic Shared Supervisor', 'Synthetic Matching Name', 'Synthetic  Matching Name')
        foreign = m.Organisation(name='Other synthetic organisation')
        db.add(foreign)
        db.flush()
        _, outsider = other_department_people(db, foreign.id, 'Synthetic Other Member')
    return person, supervisor, ambiguous, outsider


def set_sharing(h, enabled):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).share_people_between_departments = enabled


def people_on_session(h, person, supervisor, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00'):
    return [{'person_id': person, 'start': start, 'end': end},
            {'person_id': h.seed['people'][0], 'supervisor_person_id': supervisor, 'start': start, 'end': end}]


def saved_people_on_session(h, workspace, shift_id):
    row = next(row for row in h.detail(workspace)['shifts'] if row['id'] == shift_id)
    return {(p['person_id'], p.get('supervisor_person_id')) for p in row['participants']}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_session_write_checks_shared_people_and_retains_saved_references(h, shared_session_people):
    person, supervisor, ambiguous, outsider = shared_session_people
    workspace = h.workspace()
    assert h.shift(workspace, people=[person], status=404)['error']['code'] == 'NOT_FOUND'
    set_sharing(h, True)
    picker = f"/api/people-picker?workspace_id={workspace['id']}&day=2026-10-04&q=Shared"
    choices = h.get('coordinator', picker)['people']
    assert {(p['id'], p['ambiguous']) for p in choices} == {(person, False), (supervisor, False)}
    for refused in (ambiguous, outsider):
        assert h.shift(workspace, people=[refused], status=404)['error']['code'] == 'NOT_FOUND'
    assert not h.detail(workspace)['shifts']

    participants = people_on_session(h, person, supervisor)
    made = h.shift(workspace, people=participants)
    workspace, shift_id = made['workspace'], made['shift_id']
    expected = {(person, None), (h.seed['people'][0], supervisor)}
    assert saved_people_on_session(h, workspace, shift_id) == expected
    set_sharing(h, False)
    participants[0]['fixed'] = True
    row = h.detail(workspace)['shifts'][0]
    payload = {key: row[key] for key in s.ShiftInput.model_fields}
    misplaced = [participants[0], {**participants[1], 'supervisor_person_id': person}]
    refused = h.command('coordinator', 'shift.update', {**payload, 'workspace_id': workspace['id'],
        'shift_id': shift_id, 'participants': misplaced}, revision=workspace['revision'], status=404)
    assert refused['error']['code'] == 'NOT_FOUND'
    assert saved_people_on_session(h, workspace, shift_id) == expected
    saved = h.command('coordinator', 'shift.update', {**payload, 'workspace_id': workspace['id'],
        'shift_id': shift_id, 'participants': participants}, revision=workspace['revision'])
    assert saved_people_on_session(h, saved['workspace'], shift_id) == expected
    for shared in (person, supervisor):
        h.get('coordinator', f'/api/people/{shared}/card', status=404)
    stored = h.detail(saved['workspace'])['shifts'][0]['participants']
    assert next(p for p in stored if p['person_id'] == person)['fixed'] is True


def test_copy_previous_keeps_saved_shared_participant_and_supervisor(h, shared_session_people):
    person, supervisor, *_ = shared_session_people
    set_sharing(h, True)
    source = h.shift(h.workspace(), people=people_on_session(h, person, supervisor))['workspace']
    set_sharing(h, False)
    copied = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic copied rota', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18',
        'source_workspace_id': source['id'], 'source_revision': source['revision'], 'copy_people': True})['workspace']
    [row] = h.detail(copied)['shifts']
    assert saved_people_on_session(h, copied, row['id']) == {(person, None), (h.seed['people'][0], supervisor)}


def test_regenerating_a_series_keeps_people_saved_on_the_series_and_occurrence(h, shared_session_people):
    from .test_series_overlap_api import candidate, reviewed

    person, supervisor, *_ = shared_session_people
    template = reviewed(h, candidate(h))
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RecurringSeries, template['id'])
        row.definition = {**row.definition, 'default_person_ids': [person]}
    workspace = h.workspace()
    workspace = h.command('coordinator', 'series.expand', {
        'workspace_id': workspace['id'], 'series_id': template['id']}, revision=workspace['revision'])['workspace']
    [occurrence] = h.detail(workspace)['shifts']
    with transaction(h.app.state.engine, write=True) as db:
        assignment = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == occurrence['id']))
        assignment.supervisor_person_id = supervisor
    reply = h.command('coordinator', 'series.reconcile', {'workspace_id': workspace['id'],
        'series_id': template['id'], 'expected_series_revision': template['revision'], 'from_on': '2026-10-05',
        'replace_modified': True, 'participant_policy': 'preserve_offsets',
        'reason': 'Keep previously assigned people'}, revision=workspace['revision'])
    assert reply['updated_count'] == 1
    assert saved_people_on_session(h, reply['workspace'], occurrence['id']) == {(person, supervisor)}


def test_bulk_session_creation_and_edit_use_the_same_shared_people_rules(h, shared_session_people):
    from .test_bulk import REASON, preview
    from .test_bulk_draft_session_creation import creation

    person, supervisor, *_ = shared_session_people
    workspace = h.workspace()
    item = creation(h, workspace)
    value = item['payload']
    value['participants'] = people_on_session(h, person, supervisor, value['start'], value['end'])
    body = {'items': [item], 'reason': REASON}
    refused = preview(h, 'coordinator', body)
    assert refused['counts']['problem'] == 1
    assert refused['items'][0]['issues'][0]['code'] == 'NOT_FOUND'
    set_sharing(h, True)
    added = h.command('coordinator', 'bulk.apply', body)
    assert added['counts']['changed'] == 1
    [row] = h.detail(workspace)['shifts']
    expected = {(person, None), (h.seed['people'][0], supervisor)}
    assert saved_people_on_session(h, workspace, row['id']) == expected

    set_sharing(h, False)
    edit = {'item_kind': 'shift.update', 'selection': {'collection': 'sessions', 'include_ids': [row['id']]},
            'changes': [{'field': 'location_id', 'how': 'set', 'value': h.seed['locations'][1]}], 'reason': REASON}
    checked = preview(h, 'coordinator', edit)
    assert checked['counts']['ready'] == 1, checked['items']
    updated = h.command('coordinator', 'bulk.apply', edit, expected_fingerprint=checked['fingerprint'])
    assert updated['counts']['changed'] == 1
    assert h.detail(workspace)['shifts'][0]['location_id'] == h.seed['locations'][1]
    assert saved_people_on_session(h, workspace, row['id']) == expected
