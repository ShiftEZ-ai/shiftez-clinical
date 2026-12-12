"""Publication ancestry is not ownership of a published-change workspace."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api.services import published_changes as changes


@pytest.mark.parametrize('owner', ['hidden', 'submitted', 'swap', 'ordinary', 'preview'])
def test_only_owned_change_lists_scope_validation_while_all_amendments_keep_issued_types(monkeypatch, owner):
    workspace = SimpleNamespace(id='candidate', base_publication_id='publication', department_id='d')
    publication = SimpleNamespace(id='publication', department_id='d')
    shift = {'id': 'issued', 'assignment_type_id': 't', 'location_id': 'l', 'service_ids': [],
             'start': '2026-10-04T08:00:00Z', 'end': '2026-10-04T12:00:00Z',
             'type_revision': 1, 'type_snapshot': {}, 'participants': [], 'cancelled': False,
             'locked': False, 'attributes': {}, 'series_id': None}
    row = SimpleNamespace(workspace_id='candidate' if owner == 'hidden' else 'hidden',
                          changes=[{'workspace_id': 'candidate'}] if owner == 'submitted' else [])
    own = [{**shift, 'id': 'copy', 'workspace_id': workspace.id}]
    db = SimpleNamespace(get=Mock(return_value=publication), scalar=Mock(return_value=None))
    monkeypatch.setattr(changes, 'change_list', lambda *args: None if owner == 'ordinary' else row)
    monkeypatch.setattr(changes.schedule, 'in_force_snapshot', lambda *args: {'shifts': [shift]})
    monkeypatch.setattr(changes, 'workspace_shifts', lambda *args: own)
    data = {'shifts': own, 'focus_ids': ['copy'], 'organisation': {'timezone': 'UTC'}}
    original = deepcopy(data)
    result = changes.validation_scope(db, workspace, data, **({'own': own} if owner == 'preview' else {}))
    assert result is (owner in {'hidden', 'submitted', 'preview'})
    assert data['_issued_type_versions'] == {'copy'}
    if not result:
        assert data == {**original, '_issued_type_versions': {'copy'}}
    else:
        assert data['person_rule_subjects'] == data['quota_subjects'] == set()
        assert data['_published_session_checks'] == set()


def test_swap_ownership_precedes_activity_of_other_change_entries(monkeypatch):
    workspace = SimpleNamespace(id='swap', base_publication_id='publication', status='draft')
    publication = SimpleNamespace(id='publication')
    row = SimpleNamespace(workspace_id='other', changes=[{'workspace_id': 'other'}])
    monkeypatch.setattr(changes, 'change_list', lambda *args: row)
    db = SimpleNamespace(scalar=Mock(return_value='owned swap'))
    assert changes.owns_publication_changes(db, workspace, publication)

    db.scalar.return_value = None
    row.changes[0]['status'] = 'submitted'
    assert not changes.owns_publication_changes(db, workspace, publication)
    row.changes[0]['status'] = 'withdrawn'
    assert changes.owns_publication_changes(db, workspace, publication)


def test_foreign_department_publication_cannot_scope_or_mutate_validation(monkeypatch):
    workspace = SimpleNamespace(id='w', base_publication_id='pub', department_id='d')
    db = SimpleNamespace(get=Mock(return_value=SimpleNamespace(department_id='other')))
    data = {'focus_ids': ['unchanged']}
    assert not changes.validation_scope(db, workspace, data)
    assert data == {'focus_ids': ['unchanged']}


def test_owned_changes_keep_people_simultaneous_peers_and_quota_days(monkeypatch):
    workspace = SimpleNamespace(id='candidate', base_publication_id='pub', department_id='d')
    publication = SimpleNamespace(id='pub', department_id='d')
    person = lambda pid: {'person_id': pid, 'start': '2026-10-04T08:00:00Z',
        'end': '2026-10-04T12:00:00Z', 'participation': 'staff', 'overtime': False}
    base = {'id': 'old', 'assignment_type_id': 't', 'location_id': 'l', 'service_ids': [],
        'start': '2026-10-04T08:00:00Z', 'end': '2026-10-04T12:00:00Z',
        'type_revision': 1, 'type_snapshot': {}, 'participants': [person('first')],
        'cancelled': False, 'locked': False, 'attributes': {}, 'series_id': None}
    peer = {**base, 'id': 'old-peer', 'location_id': 'peer', 'participants': []}
    later = {**base, 'id': 'old-later', 'start': '2026-10-08T08:00:00Z',
             'end': '2026-10-08T12:00:00Z', 'participants': []}
    own = [{**base, 'id': 'changed', 'participants': [person('second')]},
           {**peer, 'id': 'peer'}, {**later, 'id': 'later'}]
    own = [{**row, 'workspace_id': workspace.id} for row in own]
    neighbour = {**later, 'id': 'other-rota', 'participants': [person('first')]}
    db = SimpleNamespace(get=Mock(return_value=publication), scalar=Mock(return_value=None))
    monkeypatch.setattr(changes, 'change_list', lambda *args: SimpleNamespace(workspace_id=workspace.id, changes=[]))
    monkeypatch.setattr(changes.schedule, 'in_force_snapshot', lambda *args: {'shifts': [base, peer, later]})
    monkeypatch.setattr(changes, 'workspace_shifts', lambda *args: own)
    data = {'shifts': [*own, neighbour], 'focus_ids': ['changed', 'peer', 'later'], 'organisation': {'timezone': 'UTC'}}
    assert changes.validation_scope(db, workspace, data)
    assert data['_published_session_checks'] == {'changed', 'peer'}
    assert data['focus_ids'] == ['changed', 'other-rota', 'peer']
    assert data['person_rule_subjects'] == data['quota_subjects'] == {'first', 'second'}
    assert data['quota_dates'] == ('2026-10-04', '2026-10-04')
    assert data['_issued_type_versions'] == {'changed', 'peer', 'later'}


def test_availability_only_scope_keeps_unavailable_people_peers_and_quota_days(monkeypatch):
    _check_unavailable_scope(monkeypatch, 'leave')


@pytest.mark.parametrize('cause', ['source_copy', 'destination', 'destination_copy', 'successor',
                                  'successor_chain', 'live_successor_chain'])
def test_current_protection_rechecks_the_published_duty_and_its_peers(monkeypatch, cause):
    _check_unavailable_scope(monkeypatch, cause)


def _check_unavailable_scope(monkeypatch, cause):
    workspace = SimpleNamespace(id='candidate', base_publication_id='pub', department_id='d')
    person = {'person_id': 'first', 'start': '2026-10-04T08:00:00Z', 'end': '2026-10-04T12:00:00Z',
              'participation': 'staff', 'overtime': False}
    duty = {'id': 'issued', 'assignment_type_id': 't', 'location_id': 'l', 'service_ids': [],
            'start': person['start'], 'end': person['end'], 'type_revision': 1,
            'type_snapshot': {'definition': {'requirements': []}},
            'participants': [person], 'cancelled': False, 'locked': False, 'attributes': {}, 'series_id': None}
    peer = {**duty, 'id': 'issued-peer', 'location_id': 'peer', 'participants': []}
    later = {**duty, 'id': 'issued-later', 'start': '2026-10-08T08:00:00Z',
             'end': '2026-10-08T12:00:00Z', 'participants': []}
    own = [{**row, 'id': sid, 'workspace_id': workspace.id}
           for row, sid in ((duty, 'copy'), (peer, 'peer'), (later, 'later'))]
    publication = SimpleNamespace(id='pub', department_id='d')
    db = SimpleNamespace(get=Mock(return_value=publication), scalar=Mock(return_value=None))
    monkeypatch.setattr(changes, 'change_list', lambda *args: SimpleNamespace(workspace_id=workspace.id, changes=[]))
    monkeypatch.setattr(changes.schedule, 'in_force_snapshot', lambda *args: {'shifts': [duty, peer, later]})
    neighbour = {**later, 'id': 'other-rota', 'participants': [
        {**person, 'start': later['start'], 'end': later['end']}]}
    data = {'shifts': [*own, neighbour], 'organisation': {'timezone': 'UTC'},
            'availability': [{'id': 'other-leave', 'person_id': 'second',
                              'start': '2026-10-04T09:00:00Z', 'end': '2026-10-04T10:00:00Z'}]}
    if cause == 'leave':
        data['availability'].append({'id': 'leave', 'person_id': 'first',
                                     'start': '2026-10-04T09:00:00Z', 'end': '2026-10-04T10:00:00Z'})
    else:
        rank = {'id': 'rank', 'starts_on': '2026-01-01', 'ends_on': '2026-10-04', 'active': True}
        protection = {
            'id': 'destination' if cause == 'destination' else 'scope-copy', 'status': 'active',
            'department_id': 'd', '_current_safety_scope': True,
            'definition': {'severity': 'mandatory', 'scope': {'category_id': 'rank'},
                           'rule': {'kind': 'restriction', 'weekdays': [6], 'start_time': '09:00', 'end_time': '10:00'}},
        }
        if cause in ('source_copy', 'destination_copy'):
            protection['_source_policy_id'] = 'source' if cause == 'source_copy' else 'destination'
        if cause == 'successor':
            protection['definition']['merged_ids'] = ['destination']
        data.update(
            types={'t': {'department_id': 'd'}}, people={'first': {'id': 'first'}, 'second': {'id': 'second'}},
            categories={'rank': rank, 'base-rank': {**rank, 'id': 'base-rank', 'ends_on': None}},
            memberships=[{'person_id': 'first', 'category_id': ident, 'department_id': 'd', 'starts_on': '2026-01-01'}
                         for ident in ('rank', 'base-rank')],
            _current_safety_scope_inputs={'categories': {'rank': {**rank, 'ends_on': None}}},
            policies=[protection],
            source_bindings=[{'source_policy_id': 'source', 'source_revision': 1,
                              'source_order': 0, 'source_catalogue_id': 'protected_time',
                              'destinations': [{'kind': 'policy', 'id': 'destination', 'line_id': 'line'}]}],
        )
        if cause in ('successor_chain', 'live_successor_chain'):
            first_revision = {**protection, 'id': 'first-revision', 'status': 'retired',
                              '_current_safety_scope': False,
                              'definition': {**protection['definition'], 'replaces_id': 'destination'}}
            protection['definition']['merged_ids'] = ['first-revision']
            if cause == 'successor_chain':
                data['policies'].append(first_revision)
            else:
                data['_live_safety_staleness'] = {'policies': [first_revision]}
        captured = deepcopy(data)
        captured.pop('_current_safety_scope_inputs')
        assert changes.validation_scope(db, workspace, captured)
        assert captured['_published_session_checks'] == set()

    assert changes.validation_scope(db, workspace, data)
    assert data['_published_session_checks'] == {'copy', 'peer'}
    assert data['focus_ids'] == ['copy', 'other-rota', 'peer']
    assert data['person_rule_subjects'] == data['quota_subjects'] == {'first'}
    assert data['quota_dates'] == ('2026-10-04', '2026-10-04')
    assert data['_issued_type_versions'] == {'copy', 'peer', 'later'}


@pytest.fixture
def issued_cover_scope(monkeypatch):
    workspace = SimpleNamespace(id='candidate', base_publication_id='pub', department_id='d')
    publication = SimpleNamespace(id='pub', department_id='d', validation={})
    db = SimpleNamespace(get=Mock(return_value=publication), scalar=Mock(return_value=None))
    monkeypatch.setattr(changes, 'change_list', lambda *args: SimpleNamespace(workspace_id=workspace.id, changes=[]))
    duty = {'id': 'issued', 'assignment_type_id': 't', 'location_id': 'l', 'service_ids': ['clinic'],
            'start': '2026-10-04T22:00:00Z', 'end': '2026-10-05T02:00:00Z', 'type_revision': 1,
            'type_snapshot': {'definition': {'allowed_category_ids': ['rank']}}, 'cancelled': False,
            'locked': False, 'attributes': {}, 'series_id': None}
    duty['participants'] = [
        {'person_id': pid, 'start': duty['start'], 'end': duty['end'], 'participation': 'staff', 'overtime': False}
        for pid in ('first', 'second')]
    earlier = {**duty, 'id': 'earlier', 'start': '2026-10-03T22:00:00Z', 'end': '2026-10-04T02:00:00Z'}
    earlier['participants'] = [{**p, 'start': earlier['start'], 'end': earlier['end']} for p in duty['participants']]
    monkeypatch.setattr(changes.schedule, 'in_force_snapshot', lambda *args: {'shifts': [duty, earlier]})
    data = {'shifts': [{**duty, 'id': 'copy', 'workspace_id': workspace.id},
                       {**earlier, 'id': 'earlier-copy', 'workspace_id': workspace.id}],
            'organisation': {'timezone': 'UTC'}, 'types': {'t': {'department_id': 'd'}},
            'people': {'first': {'active': True}, 'second': {'active': True}}, 'categories': {'rank': {}},
            'memberships': [{'person_id': pid, 'department_id': 'd', 'category_id': 'rank'}
                            for pid in ('first', 'second')],
            'eligibilities': [{'id': pid, 'person_id': pid, 'service_id': 'clinic'} for pid in ('first', 'second')],
            'policies': []}
    assert changes.validation_scope(db, workspace, data)
    assert not data['_published_session_checks']
    return db, workspace, data


def test_membership_ending_during_participation_adds_unchanged_duty_to_scope(issued_cover_scope):
    db, workspace, data = issued_cover_scope
    data['memberships'][0]['ends_on'] = '2026-10-05'

    assert changes.validation_scope(db, workspace, data)
    assert data['_published_session_checks'] == {'copy'}
    assert data['person_rule_subjects'] == {'first'}


def test_service_eligibility_ending_during_participation_adds_unchanged_duty_to_scope(issued_cover_scope):
    db, workspace, data = issued_cover_scope
    data['eligibilities'][0]['ends_on'] = '2026-10-05'

    assert changes.validation_scope(db, workspace, data)
    assert data['_published_session_checks'] == {'copy'}
    assert data['person_rule_subjects'] == {'first'}


def test_person_tag_matching_dated_restriction_adds_unchanged_duty_to_scope(issued_cover_scope):
    db, workspace, data = issued_cover_scope
    data['policies'] = [{'id': 'restriction', 'department_id': 'd', 'status': 'active',
        'starts_on': '2026-10-05', 'definition': {'rule': {'kind': 'restriction',
        'weekdays': list(range(7)), 'start_time': '00:00', 'end_time': '24:00'},
        'scope': {'tags': ['Restricted']}, 'severity': 'mandatory'}}]
    assert changes.validation_scope(db, workspace, data)
    assert not data['_published_session_checks']

    data['people']['first']['tags'] = ['Restricted']
    assert changes.validation_scope(db, workspace, data)
    assert data['_published_session_checks'] == {'copy'}
    assert data['person_rule_subjects'] == {'first'}
