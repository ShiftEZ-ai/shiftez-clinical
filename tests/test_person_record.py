"""A catalogue person belongs to the department before ranks or sign-ins exist."""
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services.catalogue import write_catalogue
from packages.contracts import schemas as s
from tests.governance_support import identity, second_department


def test_person_edit_validates_audits_and_preserves_explicit_test_status(h):
    person = h.configure("people", {"display_name": "Synthetic profile (test)"})["record"]
    assert person["is_test"] is False

    def edit(row, value, role="coordinator", status=200):
        return h.command(role, "catalogue.update", {"catalogue": "people", "value": value,
            "reason": "Classify synthetic profile"}, row["id"], row["revision"], status=status)

    flagged_value = {"display_name": person["display_name"], "is_test": True}
    edit(person, flagged_value, role="staff", status=403)
    edit(person, {**flagged_value, "is_test": "true"}, status=422)
    marked = edit(person, flagged_value)["record"]
    renamed = edit(marked, {"display_name": "Renamed synthetic profile"})["record"]
    assert renamed["is_test"] is True
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.TestClassification.id).where(m.TestClassification.person_id == person['id'])) is not None
    cleared = edit(renamed, {"display_name": renamed["display_name"], "is_test": False})["record"]
    assert cleared["is_test"] is False
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.TestClassification.id).where(m.TestClassification.person_id == person['id'])) is None
        versions = list(db.scalars(select(m.DefinitionHistory).where(m.DefinitionHistory.kind == "people",
            m.DefinitionHistory.object_id == person["id"]).order_by(m.DefinitionHistory.object_revision)))
        assert [row.snapshot["is_test"] for row in versions] == [False, True, True, False]
        assert all(row.reason == "Classify synthetic profile" and row.actor_id == h.seed["identities"]["coordinator"]
                   for row in versions[1:])



@pytest.mark.parametrize('bulk', [False, True])
def test_undoing_a_new_test_person_removes_its_classification(h, bulk):
    person = h.configure('people', {'display_name': 'Synthetic undo profile', 'is_test': True})['record']
    assert person['is_test'] is True
    marked = select(m.TestClassification.id).where(m.TestClassification.person_id == person['id'])
    with transaction(h.app.state.engine) as db:
        assert db.scalar(marked) is not None
    reason = 'Undo synthetic test profile'
    if bulk:
        h.command('admin', 'bulk.apply', {'item_kind': 'catalogue.undo_create', 'common': {'catalogue': 'people'},
            'items': [{'target_id': person['id'], 'expected_revision': person['revision'], 'payload': {}}],
            'reason': reason})
    else:
        h.command('admin', 'catalogue.undo_create', {'catalogue': 'people', 'reason': reason},
                  person['id'], person['revision'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Person, person['id']) is None
        assert db.scalar(marked) is None

def test_partial_people_update_preserves_omissions_and_undo_restores_preimage(pg):
    before = pg.configure('people', {
        'display_name': 'Synthetic person', 'active': False, 'inactive_from': '2026-10-01',
        'title': 'Synthetic title', 'staff_number': 'T42', 'directory_order': 37,
        'work_phone': '5550181', 'work_extension': '4321', 'pager': '551122',
        'short_code': 'P42', 'tags': ['Synthetic tag'],
    })['record']
    value = {'display_name': 'Updated synthetic person', 'title': '', 'inactive_from': None, 'tags': []}
    payload = {'catalogue': 'people', 'value': value, 'reason': 'Edit synthetic person'}
    command = {'kind': 'catalogue.update', 'target_id': before['id'],
               'expected_revision': before['revision'], 'payload': payload}
    original = {key: before[key] for key in s.PersonInput.model_fields}
    wanted = {**original, **value}
    preview = pg.client('admin').post('/api/catalogue/preview', json=command)
    assert preview.status_code == 200, preview.text
    trial = preview.json()
    outcome = pg.command('admin', command['kind'], payload, before['id'], before['revision'],
                         expected_fingerprint=trial['source_fingerprint'])
    after = outcome['record']
    assert {key: after[key] for key in wanted} == wanted
    assert {key: trial['proposed'][key] for key in wanted} == wanted
    assert outcome['previous_value'] == original
    undone = pg.configure('people', outcome['previous_value'], after['id'], after['revision'])['record']
    assert {key: undone[key] for key in original} == original
    with transaction(pg.app.state.engine) as db:
        history = db.query(m.DefinitionHistory).filter_by(kind='people', object_id=before['id']).order_by(
            m.DefinitionHistory.object_revision).all()
        assert [{key: row.snapshot[key] for key in original} for row in history] == [original, wanted, original]
        assert db.query(m.AuditEvent).filter_by(action='catalogue.update', target_id=before['id']).count() == 2


@pytest.mark.parametrize('role', s.ROLE_NAMES)
def test_new_department_person_returns_empty_records_for_authorized_roles(h, role):
    if role not in h.seed['identities']:
        identity(h, role, [role])
    person = h.configure('people', {'display_name': 'New department person (test)'})['record']['id']
    with transaction(h.app.state.engine) as db:
        assert not db.query(m.Membership).filter_by(person_id=person).count()
        assert not db.query(m.Identity).filter_by(person_id=person).count()
    readers = {'admin', 'coordinator', 'approver', 'programme_lead', 'auditor'}
    for area in ('fairness', 'score', 'workload', 'availability', 'accounts', 'sessions'):
        allowed = role in (readers if area in {'fairness', 'score', 'workload'} else
                           {'admin', 'coordinator', 'approver'} if area == 'availability' else {'admin'})
        query = '?start=2026-10-01&end=2026-11-01' if area == 'availability' else ''
        result = h.get(role, f'/api/people/{person}/{area}{query}', status=200 if allowed else 403)
        if not allowed:
            continue
        assert result['person_id'] == person
        if area == 'fairness':
            assert result['goals'] == []
        elif area == 'score':
            assert result['draft'] is None and result['published'] is None
        elif area == 'workload':
            assert all(p['totals']['duties'] == p['totals']['hours'] == 0 for p in result['periods'])
        elif area == 'availability':
            assert result['availability'] == result['requests'] == result['patterns'] == []
        else:
            assert result[area] == []
    for area in ('swaps', 'wishes'):
        allowed = role in (readers if area == 'wishes' else {'admin', 'coordinator', 'approver'})
        result = h.get(role, f'/api/{area}?person_id={person}', status=200 if allowed else 403)
        if allowed:
            assert result[area] == []


def test_catalogue_ownership_does_not_admit_other_department_people(h):
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Other department (test)')
        db.add(other)
        db.flush()
        actor = Actor(h.seed['identities']['admin'], other.id, h.seed['organisation_id'],
                      'Synthetic administrator', frozenset({'admin'}), None, 'synthetic-session')
        command = s.Command(kind='catalogue.create', payload={
            'catalogue': 'people', 'value': {'display_name': 'Other department only (test)'},
            'reason': 'Synthetic other department record'})
        person = write_catalogue(db, actor, command)['record']['id']
        db.add(m.Availability(department_id=other.id, person_id=person, kind='recorded_leave',
                              private_reason='Synthetic other department leave',
                              start=m.now(), end=m.now().replace(year=m.now().year + 1),
                              recorded_by=actor.identity_id))
    for area in ('fairness', 'score', 'workload', 'availability', 'accounts', 'sessions'):
        query = '?start=2026-10-01&end=2026-11-01' if area == 'availability' else ''
        h.get('admin', f'/api/people/{person}/{area}{query}', status=404)
    for area in ('swaps', 'wishes'):
        h.get('admin', f'/api/{area}?person_id={person}', status=404)


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_people_reads_and_edits_follow_department(request, database):
    h = request.getfixturevalue(database)
    second_department(h)
    local = h.seed['people'][0]
    person = h.configure('people', {'display_name': 'Synthetic separate person'}, role='separate-admin')['record']
    remote = person['id']
    for role, included, excluded in (('admin', local, remote), ('staff', local, remote),
                                      ('separate-admin', remote, local), ('separate-staff', remote, local)):
        listed = {row['id'] for row in h.get(role, '/api/directory')['people']}
        assert included in listed and excluded not in listed
        assert h.get(role, f'/api/people/{excluded}/card', status=404)['error']['code'] == 'NOT_FOUND'
        for person_id in listed:
            assert h.get(role, f'/api/people/{person_id}/card')['person']['id'] == person_id
    for role, included, excluded in (('admin', local, remote), ('separate-admin', remote, local)):
        listed = {row['id'] for row in h.get(role, '/api/catalogues?include=people&people_scope=department')['people']}
        assert included in listed and excluded not in listed
        response = h.client(role).get('/api/search/references', params={
            'collection': 'people', 'kind': 'people', 'q': person['display_name']})
        assert response.status_code == 200, response.text
        assert {row['id'] for row in response.json()['items']} == ({remote} if included == remote else set())
    for role in ('staff', 'separate-staff'):
        h.get(role, '/api/catalogues?include=people', status=403)
        response = h.client(role).get('/api/search/references', params={
            'collection': 'people', 'kind': 'people', 'q': person['display_name']})
        assert response.status_code == 403, response.text
    for value in ({'display_name': 'Synthetic revised name'}, {'display_name': person['display_name'], 'active': False}):
        assert h.configure('people', value, remote, person['revision'], status=404)['error']['code'] == 'NOT_FOUND'
        assert h.configure('people', value, remote, person['revision'], role='staff', status=403)['error']['code'] == 'FORBIDDEN'
        person = h.configure('people', value, remote, person['revision'], role='separate-admin')['record']
    assert not person['active']
    assert h.get('separate-admin', f'/api/people/{remote}/card')['person']['id'] == remote


def test_people_counts_and_bulk_rows_use_the_department_directory(h):
    second_department(h)
    staff_label = s.ROLE_LABELS['staff']
    for index in range(4, 7):
        h.configure('people', {'display_name': f'{staff_label} {index:02}(test)'}, role='separate-admin')
    local = h.configure('people', {'display_name': f'{staff_label} 07(test)'})['record']['id']
    expected = {*h.seed['people'], local}
    directory = h.get('staff', '/api/directory')['people']
    assert {row['id'] for row in directory} == expected
    assert h.get('admin', '/api/catalogues?include=people&people_scope=department&counts_only=true')['counts']['people'] == len(directory)
    setup = h.get('admin', '/api/catalogues?include=people&include=eligibilities&people_scope=department')
    assert {row['id'] for row in setup['people'] if row['active']} == expected
    assert {row['id'] for row in setup['people'] if not row['current_category_ids']} == {local}
    assert {row['person_id'] for row in setup['eligibilities']} == expected - {local}
    assert h.get('admin', '/api/people/summary') == {
        'active_people': len(h.seed['people']), 'people_without_current_rank': 0}
    attention = {item['key']: item['count'] for item in h.get('admin', '/api/home')['attention']}
    assert {'no_eligibility', 'no_rank'}.isdisjoint(attention)

    query = {'selection': {'collection': 'people'}, 'columns': ['active']}
    response = h.client('admin').post('/api/bulk/rows', json=query)
    assert response.status_code == 200, response.text
    page = response.json()
    assert page['total'] == len(directory)
    assert {row['id'] for row in page['rows']} == expected
    assert all(row['active'] is True for row in page['rows'])
    denied = h.client('staff').post('/api/bulk/rows', json=query)
    assert denied.status_code == 403, denied.text


def test_night_named_duty_does_not_invent_a_department_night_definition(h):
    duty = h.configure('assignment_types', {
        'name': 'Night duty (test)', 'starts_on': '2020-01-01',
        'definition': {'schema_version': 1}})['record']
    w = h.shift(h.workspace(), start='2026-10-04T22:00:00+02:00', end='2026-10-05T02:00:00+02:00',
                typ=duty['id'])['workspace']
    h.publish(w)
    result = h.get('staff', f"/api/people/{h.seed['people'][0]}/workload?on={date(2026, 10, 5)}")
    assert result['unsupported_metrics'] == ['nights']
    assert all(p['totals']['nights'] is None for p in result['periods'])
    month = next(p for p in result['periods'] if p['key'] == 'this_month')
    assert month['totals']['duties'] == 1 and month['totals']['hours'] == 4
