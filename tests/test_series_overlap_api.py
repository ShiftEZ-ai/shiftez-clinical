"""HTTP recurrence conflicts, exact acknowledgement, occurrence commands and evidence."""
import copy
import json
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.time import aware
from tests.test_audit_availability_dst import ZONE
from tests.governance_support import identity, second_department
from tests.test_alpha_calendar import programme
from tests.test_series_reconciliation import materialise, reconcile


REASON = 'Review every synthetic recurring conflict'
PRIVATE = 'Confidential synthetic reason never disclosed in recurrence evidence'
MONDAYS = {'2026-10-05', '2026-10-12', '2026-10-19', '2026-10-26'}


def candidate(h, name='Synthetic recurring clinic', weekday=0, service=0):
    return s.SeriesInput(name=name, starts_on='2026-10-01', ends_on='2026-11-01',
        assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], definition={
            'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04', 'days': [{'weekday': weekday, 'start_time': '08:00', 'end_time': '12:00'}],
            'service_ids': [h.seed['services'][service]], 'default_person_ids': [h.seed['people'][0]],
            'usual_assignees_fixed': True}).model_dump(mode='json')


def value_of(row):
    return s.SeriesInput.model_validate({key: row[key] for key in s.SeriesInput.model_fields}).model_dump(mode='json')


def preview(h, value, row=None, role='admin', status=200):
    response = h.client(role).post('/api/series/preview', json={'value': value,
        **({'series_id': row['id'], 'expected_revision': row['revision']} if row else {})})
    assert response.status_code == status, response.text
    return response.json()


def save(h, value, row=None, token=None, role='admin', status=200):
    return h.command(role, 'catalogue.update' if row else 'catalogue.create', {
        'catalogue': 'recurring_series', 'value': value, 'reason': REASON,
        **({'overlap_acknowledgement': token} if token is not None else {})},
        row['id'] if row else None, row['revision'] if row else None, status=status)


def reviewed(h, value):
    return save(h, value, token=preview(h, value)['conflict_token'])['record']


def apply_action(h, action, role='admin', status=200):
    return h.command(role, action['kind'], action['payload'], action.get('target_id'),
        action.get('expected_revision'), status=status)


def absence(h, day='2026-10-12', kind='recorded_leave'):
    return h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0], 'kind': kind,
        'start': day + 'T08:00:00+02:00', 'end': day + 'T12:00:00+02:00', 'private_reason': PRIVATE})['record']


def state(h):
    with transaction(h.app.state.engine) as db:
        return [db.scalar(select(func.count()).select_from(cls)) for cls in (
            m.RecurringSeries, m.Shift, m.Assignment, m.DefinitionHistory, m.AuditEvent, m.CommandReceipt)]


def test_unsaved_and_saved_previews_list_every_series_oneoff_and_leave_without_writes(h):
    peer = reviewed(h, candidate(h, 'Synthetic peer clinic', service=1))
    oneoff = h.shift(h.workspace(), '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['shift_id']
    leave = absence(h)
    before = state(h)
    result = preview(h, candidate(h))
    assert state(h) == before
    assert len(result['occurrences']) == 4 and len(result['conflicts']) == 6
    peer_conflicts = [row for row in result['conflicts'] if row['other_series_id'] == peer['id']]
    assert {row['date'] for row in peer_conflicts} == MONDAYS
    assert all(row['other_session_name'] == peer['name'] and row['other_clinic_ids'] == [h.seed['services'][1]]
               and row['other_clinic_names'] for row in peer_conflicts)
    assert len([row for row in result['conflicts'] if row['other_shift_id'] == oneoff]) == 1
    [unavailable] = [row for row in result['conflicts'] if row['code'] == 'UNAVAILABLE']
    assert unavailable['date'] == '2026-10-12' and unavailable['availability_id'] == leave['id']
    assert all(row['person_id'] == h.seed['people'][0] and row['person_name'] != row['person_id']
               and row['start'] < row['end'] for row in result['conflicts'])
    assert PRIVATE not in json.dumps(result)
    saved = h.get('admin', '/api/series/' + peer['id'] + '/preview')
    assert len(saved['conflicts']) == 2 and state(h) == before
    assert preview(h, value_of(peer), peer) == saved


def test_create_requires_exact_acknowledgement_and_audits_every_conflict_without_private_reasons(h):
    reviewed(h, candidate(h, 'Synthetic peer clinic'))
    absence(h)
    value = candidate(h, service=1)
    checked = preview(h, value)
    before = state(h)
    refused = save(h, value, status=409)['error']
    assert refused['code'] == 'SERIES_OVERLAP_ACKNOWLEDGEMENT'
    assert refused['details'] == checked
    assert len(refused['details']['conflicts']) == 5 and state(h) == before
    result = save(h, value, token=checked['conflict_token'])
    assert result['overlap_conflicts'] == result['conflicts']
    assert not result.get('rotation_leave_conflicts') and not result.get('warnings')
    s.CatalogueConflictDetails.model_validate({key: result[key] for key in
        ('overlap_conflicts', 'conflicts', 'conflict_token')})
    row = result['record']
    versions = h.get('admin', f"/api/catalogues/recurring_series/{row['id']}/history")['versions']
    [version] = versions
    assert version['snapshot']['overlap_acknowledged']
    assert version['snapshot']['overlap_conflict_token'] == checked['conflict_token']
    for stored, shown in zip(version['snapshot']['overlap_conflicts'], result['conflicts'], strict=True):
        assert stored == {**{key: value for key, value in shown.items() if key not in {'label', 'leave'}},
                          **({'label': 'Unavailable'} if shown['code'] != 'TIME_OVERLAP' else {})}
    assert len(version['snapshot']['overlap_conflicts']) == 5
    with transaction(h.app.state.engine) as db:
        audit = db.scalar(select(m.AuditEvent).where(m.AuditEvent.target_id == row['id'],
            m.AuditEvent.action == 'catalogue.create'))
        receipt = db.get(m.CommandReceipt, result['receipt_id'])
        assert audit.detail['receipt_id'] == receipt.id
        assert receipt.result['conflicts'] == version['snapshot']['overlap_conflicts']
    assert PRIVATE not in json.dumps([versions, result, refused])


def test_changed_conflicts_invalidate_a_create_acknowledgement(h):
    reviewed(h, candidate(h, 'Synthetic peer clinic'))
    value = candidate(h, service=1)
    checked = preview(h, value)
    absence(h)
    refused = save(h, value, token=checked['conflict_token'], status=409)['error']
    assert refused['code'] == 'SERIES_OVERLAP_ACKNOWLEDGEMENT'
    assert refused['details']['conflict_token'] != checked['conflict_token']
    assert len(refused['details']['conflicts']) == 5
    assert save(h, value, token=refused['details']['conflict_token'])['record']['name'] == value['name']


def test_preview_reads_compact_sessions_but_preserves_the_issued_duty_name(h, monkeypatch):
    from apps.api import snapshots
    from tests.test_resources_calendars import update
    workspace = h.shift(h.workspace(), '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    session, = h.detail(workspace)['shifts']
    duty = next(row for row in h.get('admin', '/api/catalogues')['assignment_types'] if row['id'] == h.seed['type'])
    update(h, 'assignment_types', duty, name='Renamed current duty')
    original = snapshots.record

    def without_full_session(row, *args, **kwargs):
        assert not isinstance(row, m.Shift), 'Preview must not copy unused session definitions and attributes'
        return original(row, *args, **kwargs)

    monkeypatch.setattr(snapshots, 'record', without_full_session)
    conflict, = preview(h, candidate(h))['conflicts']
    assert conflict['other_shift_id'] == session['id']
    assert conflict['other_session_name'].startswith(session['type_snapshot']['name'])
    assert 'Renamed current duty' not in conflict['other_session_name']


def test_edit_acknowledgement_binds_exact_proposed_values_and_revision(h):
    source = reviewed(h, candidate(h, 'Synthetic original clinic', weekday=1))
    peer = reviewed(h, candidate(h, 'Synthetic Monday peer'))
    value = value_of(source)
    value['definition']['days'][0]['weekday'] = 0
    assert save(h, value, source, status=409)['error']['code'] == 'SERIES_OVERLAP_ACKNOWLEDGEMENT'
    checked = preview(h, value, source)
    assert {row['other_series_id'] for row in checked['conflicts']} == {peer['id']}
    altered = copy.deepcopy(value)
    altered['definition']['days'][0]['start_time'] = '09:00'
    refused = save(h, altered, source, checked['conflict_token'], status=409)['error']
    assert refused['code'] == 'SERIES_OVERLAP_ACKNOWLEDGEMENT'
    updated = save(h, altered, source, refused['details']['conflict_token'])['record']
    assert updated['revision'] == source['revision'] + 1
    assert preview(h, altered, source, status=409)['error']['code'] == 'STALE_REVISION'
    assert h.get('admin', '/api/series/' + updated['id'] + '/preview')['conflicts']


def test_catalogue_impact_preview_returns_same_conflicts_and_rolls_back(h):
    reviewed(h, candidate(h, 'Synthetic peer clinic'))
    value = candidate(h, service=1)
    direct = preview(h, value)
    before = state(h)
    response = h.client('admin').post('/api/catalogue/preview', json={'kind': 'catalogue.create',
        'payload': {'catalogue': 'recurring_series', 'value': value, 'reason': REASON}})
    assert response.status_code == 200, response.text
    result = response.json()
    assert not result['committed'] and result['inventory_only']
    assert [s.SeriesOverlapConflict.model_validate(row).model_dump(mode='json') for row in result['conflicts']] == direct['conflicts']
    assert result['conflict_token'] == direct['conflict_token']
    assert state(h) == before
    applied = h.client('admin').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json={
        'kind': 'catalogue.create', 'expected_fingerprint': result['source_fingerprint'], 'payload': {
            'catalogue': 'recurring_series', 'value': value, 'reason': REASON,
            'overlap_acknowledgement': result['conflict_token']}})
    assert applied.status_code == 200, applied.text
    assert applied.json()['record']['name'] == value['name']


@pytest.mark.parametrize('kind', ['recorded_leave', 'external_commitment', 'protected_time', 'off_duty'])
def test_time_away_uses_same_conflict_contract_and_retraction_clears_it(h, kind):
    away = absence(h, kind=kind)
    value = candidate(h)
    [conflict] = preview(h, value)['conflicts']
    assert conflict['code'] == 'UNAVAILABLE' and conflict['date'] == '2026-10-12'
    assert conflict['label']
    assert conflict['availability_id'] == away['id'] and PRIVATE not in json.dumps(conflict)
    h.command('coordinator', 'availability.retract', {'reason': 'Retract synthetic time away'}, away['id'], away['revision'])
    assert preview(h, value)['conflicts'] == []


def test_external_rotation_is_returned_as_structured_time_away(h):
    _, _, cohort = programme(h)
    rotation = h.configure('rotations', {'person_id': h.seed['people'][0], 'cohort_id': cohort['id'],
        'service_id': h.seed['services'][0], 'department_available': False,
        'starts_on': '2026-10-12', 'ends_on': '2026-10-13'}, role='coordinator')['record']
    [conflict] = preview(h, candidate(h))['conflicts']
    assert conflict['code'] == 'EXTERNAL_ROTATION' and conflict['date'] == '2026-10-12'
    assert conflict['label'] == 'Unavailable'
    assert conflict['availability_id'] == rotation['id'] and conflict['other_shift_id'] is None


@pytest.mark.postgres
def test_virtual_cancel_and_undo_on_postgresql(pg):
    check_virtual_cancel_and_undo(pg)


def test_virtual_cancel_is_one_date_with_audited_undo_and_both_resolution_choices(h):
    check_virtual_cancel_and_undo(h)


def check_virtual_cancel_and_undo(h):
    first = reviewed(h, candidate(h, 'Synthetic first clinic'))
    second = reviewed(h, candidate(h, 'Synthetic second clinic', service=1))
    checked = h.get('admin', '/api/series/' + first['id'] + '/preview')
    conflict = next(row for row in checked['conflicts'] if row['date'] == '2026-10-05')
    actions = {row['side']: row for row in conflict['cancel_actions']}
    assert set(actions) == {'this', 'other'}
    assert actions['this']['label'] == 'Cancel this occurrence' and actions['this']['target_id'] == first['id']
    action = actions['other']
    assert action['label'] == 'Cancel the other occurrence'
    assert action['target_id'] == second['id'] and action['payload']['occurrence_on'] == '2026-10-05'
    cancelled = apply_action(h, action)
    assert cancelled['record']['definition']['excluded_dates'] == ['2026-10-05']
    assert cancelled['cancelled_occurrence_on'] == '2026-10-05'
    remaining = h.get('admin', '/api/series/' + first['id'] + '/preview')['conflicts']
    assert {row['date'] for row in remaining} == MONDAYS - {'2026-10-05'}
    restored = apply_action(h, cancelled['undo_command'])
    assert restored['record']['definition']['excluded_dates'] == []
    assert {row['date'] for row in h.get('admin', '/api/series/' + first['id'] + '/preview')['conflicts']} == MONDAYS
    versions = h.get('admin', f"/api/catalogues/recurring_series/{second['id']}/history")['versions']
    assert len(versions) == 3 and versions[1]['snapshot']['resolved_occurrence'] == '2026-10-05'
    assert versions[2]['snapshot']['overlap_acknowledged']
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'series.occurrence.cancel',
            m.AuditEvent.target_id == second['id'])) is not None
    assert apply_action(h, action, status=409)['error']['code'] == 'STALE_REVISION'


def test_saved_occurrence_actions_use_draft_cancel_and_do_not_recreate_cancelled_conflicts(h):
    source = reviewed(h, candidate(h, 'Synthetic materialised clinic'))
    workspace = materialise(h, source, h.workspace(start='2026-10-01', end='2026-11-01'))
    first = next(row for row in h.detail(workspace)['shifts'] if row['occurrence_on'] == '2026-10-05')
    created = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', service=1)
    workspace = created['workspace']
    [conflict] = h.get('admin', '/api/series/' + source['id'] + '/preview')['conflicts']
    actions = {row['side']: row for row in conflict['cancel_actions']}
    assert set(actions) == {'this', 'other'}
    action = actions['this']
    assert action['kind'] == 'shift.action' and action['payload']['shift_ids'] == [first['id']]
    assert actions['other']['payload']['shift_ids'] == [created['shift_id']]
    cancelled = apply_action(h, action, role='coordinator')
    assert sum(row['cancelled'] for row in h.detail(workspace)['shifts']) == 1
    assert h.get('admin', '/api/series/' + source['id'] + '/preview')['conflicts'] == []
    h.command('coordinator', 'workspace.undo', {'reason': 'Restore synthetic occurrence'},
              workspace['id'], cancelled['workspace']['revision'])
    assert len(h.get('admin', '/api/series/' + source['id'] + '/preview')['conflicts']) == 1
    refused = h.command('admin', 'series.occurrence.cancel', {'occurrence_on': '2026-10-05', 'reason': REASON},
        source['id'], source['revision'], status=409)['error']
    assert refused['code'] == 'OCCURRENCE_MATERIALISED'


@pytest.mark.parametrize('role', s.ROLE_NAMES)
def test_preview_save_and_virtual_cancel_preserve_existing_role_authority(h, role):
    source = reviewed(h, candidate(h))
    username = 'overlap_' + role
    identity(h, username, [role], h.seed['people'][0])
    allowed_preview = role in {'admin', 'coordinator', 'approver'}
    result = preview(h, candidate(h, 'Synthetic another clinic'), role=username,
                     status=200 if allowed_preview else 403)
    h.get(username, '/api/series/' + source['id'] + '/preview', status=200 if allowed_preview else 403)
    save(h, candidate(h, 'Synthetic another clinic'), token=result.get('conflict_token'),
         role=username, status=200 if role == 'admin' else 403)
    h.command(username, 'series.occurrence.cancel', {'occurrence_on': '2026-10-05', 'reason': REASON},
              source['id'], source['revision'], status=200 if role == 'admin' else 403)


def test_foreign_series_and_catalogue_references_are_not_addressable(h):
    source = reviewed(h, candidate(h, 'Synthetic foreign clinic'))
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic foreign department')
        db.add(other)
        db.flush()
        db.get(m.RecurringSeries, source['id']).department_id = other.id
        foreign = m.Service(department_id=other.id, name='Synthetic foreign service',
                            starts_on=date.fromisoformat(source['starts_on']))
        db.add(foreign)
        db.flush()
        foreign_service_id = foreign.id
    h.get('admin', '/api/series/' + source['id'] + '/preview', status=404)
    preview(h, value_of(source), source, status=404)
    h.command('admin', 'series.occurrence.cancel', {'occurrence_on': '2026-10-05', 'reason': REASON},
              source['id'], source['revision'], status=404)
    value = candidate(h)
    value['definition']['service_ids'] = [foreign_service_id]
    assert preview(h, value, status=404)['error']['message'] == 'Record not found'


def test_other_department_person_cannot_be_a_usual_assignee(h):
    second_department(h)
    label = f"{s.ROLE_LABELS['staff']} 04(test)"
    outside = h.configure('people', {'display_name': label}, role='separate-admin')['record']['id']
    value = candidate(h)
    value['definition']['default_person_ids'] = [outside]
    assert preview(h, value, status=404)['error']['code'] == 'NOT_FOUND'
    assert save(h, value, status=404)['error']['code'] == 'NOT_FOUND'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_recurring_preview_keeps_valid_days_and_saves_clock_change_decisions(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = ZONE
    typ = h.configure('assignment_types', {'name': 'Synthetic fixed clock duty', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 60, 'default_timing': {'start_time': '01:30', 'end_time': '02:30'}}})['record']
    value = candidate(h, weekday=6)
    value.update(starts_on='2027-03-07', ends_on='2027-11-22', assignment_type_id=typ['id'])
    value['definition'].update(anchor=value['starts_on'], timezone=ZONE, default_person_ids=[], usual_assignees_fixed=False,
        days=[{'weekday': 6, 'start_time': '01:30', 'end_time': '02:30'}])
    first, last = date.fromisoformat(value['starts_on']), date.fromisoformat(value['ends_on'])
    dates = {(first + timedelta(days=offset)).isoformat() for offset in range(0, (last - first).days, 7)}
    spring, autumn = '2027-03-14', '2027-11-07'

    checked = preview(h, value)
    issues = checked.get('unresolved_times', [])
    assert [(row['occurrence_on'], row['field'], row['time']['kind']) for row in issues] == [
        (spring, 'end', 'nonexistent'), (autumn, 'start', 'ambiguous')]
    assert issues[0]['time']['replacement']['time'] == '03:00'
    assert [option['utc_offset'] for option in issues[1]['time']['choices']] == ['-04:00', '-05:00']
    assert {row['occurrence_on'] for row in checked['occurrences']} == dates - {spring, autumn}
    batch = h.client('admin').post('/api/series/preview', json={'items': [{'value': value}]})
    assert batch.status_code == 200, batch.text
    assert batch.json()['items'][0].get('unresolved_times', []) == issues
    refused = save(h, value, token=checked['conflict_token'], status=422)['error']
    assert refused['code'] == 'SERIES_TIME_UNRESOLVED'
    assert refused['details'].get('unresolved_times', []) == issues

    value['definition']['time_overrides'] = {autumn: {'start': '2027-11-07T01:30:00-06:00'}}
    wrong = h.client('admin').post('/api/series/preview', json={'value': value})
    assert wrong.status_code == 422
    assert wrong.json()['error']['message'] == (
        'The chosen time does not belong to this local time. Choose one of the times offered.')

    assert save(h, value, status=422)['error']['message'] == wrong.json()['error']['message']
    value['definition']['excluded_dates'] = [autumn]
    value['definition']['time_overrides'] = {spring: {'end': issues[0]['time']['replacement']['instant']}}
    end_only = preview(h, value)
    assert end_only.get('unresolved_times', []) == issues[:1]
    assert {row['occurrence_on'] for row in end_only['occurrences']} == dates - {spring, autumn}
    refused = save(h, value, token=end_only['conflict_token'], status=422)['error']
    assert refused['code'] == 'SERIES_TIME_UNRESOLVED'
    assert refused['details'].get('unresolved_times', []) == issues[:1]

    first_fold, second_fold = [option['instant'] for option in issues[1]['time']['choices']]
    value['definition']['excluded_dates'] = [spring]
    # From the first 01:30 the duty keeps its times on the wall and lasts two real hours: it fits (#4621).
    value['definition']['time_overrides'] = {autumn: {'start': first_fold}}
    kept = preview(h, value)
    assert kept.get('unresolved_times', []) == kept.get('invalid_duration_dates', []) == []
    longer = next(row for row in kept['occurrences'] if row['occurrence_on'] == autumn)
    assert aware(longer['end']) - aware(longer['start']) == timedelta(hours=2)
    # Two hours on the wall do not: the choices stay on offer.
    value['definition']['time_overrides'] = {autumn: {'start': first_fold, 'end': '2027-11-07T08:30:00Z'}}
    too_long = preview(h, value)
    assert too_long.get('unresolved_times', []) == issues[1:]
    assert {row['occurrence_on'] for row in too_long['occurrences']} == dates - {spring, autumn}
    refused = save(h, value, token=too_long['conflict_token'], status=422)['error']
    assert refused['code'] == 'SERIES_TIME_UNRESOLVED'
    assert refused['details'].get('unresolved_times', []) == issues[1:]

    # Move both endpoints so the corrected occurrence still meets the configured one-hour duty.
    start, end = '2027-03-14T07:00:00Z', '2027-03-14T08:00:00Z'
    value['definition']['time_overrides'] = {spring: {'start': start, 'end': end}, autumn: {'start': second_fold}}
    value['definition']['excluded_dates'] = []
    reviewed = preview(h, value)
    assert reviewed.get('unresolved_times', []) == []
    assert {row['occurrence_on'] for row in reviewed['occurrences']} == dates
    row = save(h, value, token=reviewed['conflict_token'])['record']
    persisted = row['definition']['time_overrides'][spring]
    assert (aware(persisted['start']), aware(persisted['end'])) == (aware(start), aware(end))

    # A client that only edits the description cannot silently clear the correction.
    older_value = value_of(row)
    del older_value['definition']['time_overrides']
    older_value['description'] = 'Synthetic note'
    row = save(h, older_value, row=row)['record']
    assert row['definition']['time_overrides'][spring] == persisted
    spring_rota = h.workspace(start='2027-03-07', end='2027-03-18')
    spring_rota = materialise(h, row, spring_rota)
    autumn_rota = h.command('coordinator', 'workspace.create', {'name': 'Synthetic recurring test',
        'starts_on': '2027-11-07', 'ends_on': '2027-11-15', 'series_ids': [row['id']]})['workspace']
    days = {shift['occurrence_on']: shift for rota in (spring_rota, autumn_rota) for shift in h.detail(rota)['shifts']}
    assert set(days) == {'2027-03-07', spring, autumn, '2027-11-14'}
    assert (aware(days[spring]['start']), aware(days[spring]['end'])) == (aware(start), aware(end))
    assert aware(days[autumn]['start']) == aware(second_fold)
    assert aware(days[autumn]['end']) - aware(second_fold) == timedelta(hours=1)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_series_keeps_other_dates_when_offered_replacement_equals_end(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = ZONE
    value = candidate(h, weekday=6)
    spring = '2027-03-14'
    value.update(starts_on='2027-03-07', ends_on='2027-03-22')
    value['definition'].update(anchor=value['starts_on'], timezone=ZONE, default_person_ids=[], usual_assignees_fixed=False,
        days=[{'weekday': 6, 'start_time': '02:30', 'end_time': '03:00'}])
    unresolved = preview(h, value).get('unresolved_times', [])
    assert [(row['occurrence_on'], row['field']) for row in unresolved] == [(spring, 'start')]
    replacement = unresolved[0]['time']['replacement']['instant']
    value['definition']['time_overrides'] = {spring: {'start': replacement}}
    checked = preview(h, value)
    assert checked.get('unresolved_times', []) == unresolved
    expected = {'2027-03-07', '2027-03-21'}
    assert {row['occurrence_on'] for row in checked['occurrences']} == expected
    refused = save(h, value, token=checked['conflict_token'], status=422)['error']
    assert refused['code'] == 'SERIES_TIME_UNRESOLVED'
    value['definition']['excluded_dates'] = [spring]
    checked = preview(h, value)
    assert checked.get('unresolved_times', []) == []
    row = save(h, value, token=checked['conflict_token'])['record']
    rota = h.command('coordinator', 'workspace.create', {'name': 'Synthetic recurring exclusion',
        'starts_on': value['starts_on'], 'ends_on': value['ends_on'], 'series_ids': [row['id']]})['workspace']
    assert {shift['occurrence_on'] for shift in h.detail(rota)['shifts']} == expected


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_series_reports_duration_crossing_a_fold_between_ordinary_endpoints(h):
    autumn = '2027-11-07'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = ZONE
    typ = h.configure('assignment_types', {'name': 'Synthetic two-hour duty', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 180}})['record']
    value = candidate(h, weekday=6)
    value.update(starts_on='2027-10-31', ends_on='2027-11-16', assignment_type_id=typ['id'])
    value['definition'].update(anchor=value['starts_on'], timezone=ZONE, default_person_ids=[], usual_assignees_fixed=False,
        days=[{'weekday': 6, 'start_time': '00:30', 'end_time': '02:30'}])
    saved = reviewed(h, value)
    rota = materialise(h, saved, h.workspace(start=value['starts_on'], end=value['ends_on']))
    before = h.detail(rota)['shifts']
    assert autumn in {shift['occurrence_on'] for shift in before}
    with transaction(h.app.state.engine, write=True) as db:
        duty_type = db.get(m.AssignmentType, typ['id'])
        duty_type.definition = {**duty_type.definition, 'maximum_duration_minutes': 119}

    expected = {'2027-10-31', '2027-11-14'}
    for overrides in ({}, {autumn: {'start': '2027-11-07T04:30:00Z'}}):
        value['definition']['time_overrides'] = overrides
        checked = preview(h, value, saved)
        assert checked.get('unresolved_times', []) == []
        assert checked.get('invalid_duration_dates', []) == [autumn]
        assert {row['occurrence_on'] for row in checked['occurrences']} == expected
        error = save(h, value, row=saved, token=checked['conflict_token'], status=422)['error']
        assert error['code'] == 'SERIES_DURATION_INVALID'
        assert error['details'].get('invalid_duration_dates', []) == [autumn]
    refusal = reconcile(h, rota, saved, status=422, from_on=autumn)['error']
    assert refusal['details'].get('invalid_duration_dates', []) == [autumn]
    assert h.detail(rota)['shifts'] == before

    with transaction(h.app.state.engine, write=True) as db:
        duty_type = db.get(m.AssignmentType, typ['id'])
        duty_type.definition = {**duty_type.definition, 'maximum_duration_minutes': 120}
    # Two hours on the wall are within two hours, on the date of the change as on every other (#4621).
    value['definition']['time_overrides'] = {}
    checked = preview(h, value, saved)
    assert checked.get('invalid_duration_dates', []) == [] and {row['occurrence_on'] for row in checked['occurrences']} == expected | {autumn}
    value['definition']['excluded_dates'] = [autumn]
    row = save(h, value, row=saved)['record']
    new_rota = h.command('coordinator', 'workspace.create', {'name': 'Synthetic recurring exclusion',
        'starts_on': value['starts_on'], 'ends_on': value['ends_on'], 'series_ids': [row['id']]})['workspace']
    assert {shift['occurrence_on'] for shift in h.detail(new_rota)['shifts']} == expected


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_ongoing_peer_with_unresolved_fold_preserves_proposed_dates_and_blocks_save(h):
    autumn = '2027-11-07'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = ZONE
    typ = h.configure('assignment_types', {'name': 'Synthetic peer duty', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 180, 'default_timing': {'start_time': '01:30', 'end_time': '03:30'}}})['record']
    peer = candidate(h, 'Synthetic ongoing peer', weekday=6, service=1)
    peer.update(starts_on='2026-11-02', ends_on=None, assignment_type_id=typ['id'])
    peer['definition'].update(anchor=peer['starts_on'], timezone=ZONE,
        days=[{'weekday': 6, 'start_time': '01:30', 'end_time': '03:30'}])
    saved = reviewed(h, peer)
    value = copy.deepcopy(peer)
    value.update(name='Synthetic proposal', starts_on=autumn, ends_on='2027-11-16')
    value['definition']['days'] = [{'weekday': 6, 'start_time': '00:30', 'end_time': '02:30'}]
    checked = preview(h, value)
    assert checked.get('unresolved_times', []) == checked.get('invalid_duration_dates', []) == []
    assert checked.get('conflict_check_incomplete', False) is True
    assert {item['occurrence_on'] for item in checked['occurrences']} == {autumn, '2027-11-14'}
    assert [(row['date'], row['other_series_id']) for row in checked['conflicts']] == [('2027-11-14', saved['id'])]
    batch = h.client('admin').post('/api/series/preview', json={'items': [{'value': value}]})
    assert batch.status_code == 200, batch.text
    assert batch.json()['items'][0].get('conflict_check_incomplete', False) is True
    before = state(h)
    assert save(h, value, token=checked['conflict_token'], status=409)['error']['code'] == 'SERIES_OVERLAP_INCOMPLETE'
    assert state(h) == before

    monday = copy.deepcopy(value)
    monday.update(name='Synthetic next-day duty', starts_on='2027-11-08', ends_on='2027-11-09')
    monday['definition']['days'] = [{'weekday': 0, 'start_time': '11:00', 'end_time': '13:00'}]
    checked = preview(h, monday)
    assert [row['occurrence_on'] for row in checked['occurrences']] == ['2027-11-08']
    assert checked.get('conflict_check_incomplete', False) is False
    assert save(h, monday)['record']['name'] == monday['name']

    value['definition']['default_person_ids'] = [h.seed['people'][1]]
    assert preview(h, value).get('conflict_check_incomplete', False) is False
    assert save(h, value)['record']['name'] == value['name']


def overnight_peer_proposal(h):
    autumn = '2027-11-07'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = ZONE
    typ = h.configure('assignment_types', {'name': 'Synthetic overnight duty', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 180, 'default_timing': {'start_time': '23:30', 'end_time': '01:30'}}})['record']
    peer = candidate(h, 'Synthetic overnight peer', weekday=5)
    peer.update(starts_on='2026-11-02', ends_on=None, assignment_type_id=typ['id'])
    peer['definition'].update(anchor=peer['starts_on'], timezone=ZONE,
        days=[{'weekday': 5, 'start_time': '23:30', 'end_time': '01:30'}])
    reviewed(h, peer)
    proposal = copy.deepcopy(peer)
    proposal.update(name='Synthetic Sunday duty', starts_on=autumn, ends_on='2027-11-08')
    proposal['definition']['days'] = [{'weekday': 6, 'start_time': '00:30', 'end_time': '02:30'}]
    return proposal


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_unresolved_overnight_peer_checks_real_reach_into_following_day(h):
    proposal = overnight_peer_proposal(h)
    autumn = proposal['starts_on']
    checked = preview(h, proposal)
    assert checked.get('unresolved_times', []) == checked.get('invalid_duration_dates', []) == checked['conflicts'] == []
    assert [row['occurrence_on'] for row in checked['occurrences']] == [autumn]
    assert checked.get('conflict_check_incomplete', False)
    before = state(h)
    assert save(h, proposal, token=checked['conflict_token'], status=409)['error']['code'] == 'SERIES_OVERLAP_INCOMPLETE'
    assert state(h) == before


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('retained_bad_choice', [False, True])
def test_future_corrections_and_logical_cancellation_use_the_named_occurrence(h, retained_bad_choice):
    autumn = '2027-11-07'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = ZONE
    typ = h.configure('assignment_types', {'name': 'Synthetic two-hour duty', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 180, 'default_timing': {'start_time': '01:30', 'end_time': '03:30'}}})['record']
    value = candidate(h, 'Synthetic ongoing peer', weekday=6, service=1)
    value.update(starts_on='2026-11-02', ends_on=None, assignment_type_id=typ['id'])
    value['definition'].update(anchor=value['starts_on'], timezone=ZONE,
        days=[{'weekday': 6, 'start_time': '01:30', 'end_time': '03:30'}],
        time_overrides={autumn: {'start': '2027-11-07T06:30:00Z'}})
    saved = reviewed(h, value)
    assert aware(saved['definition']['time_overrides'][autumn]['start']) == aware('2027-11-07T06:30:00Z')

    bad = {autumn: {'start': '2027-11-07T06:31:00Z'}}
    value['definition']['time_overrides'] = bad
    expected = 'The chosen time does not belong to this local time. Choose one of the times offered.'
    before = state(h)
    for error in (preview(h, value, saved, status=422)['error'], save(h, value, saved, status=422)['error']):
        assert error['code'] == 'SERIES_TIME_UNRESOLVED' and error['message'] == expected
    assert state(h) == before

    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RecurringSeries, saved['id'])
        row.definition = {**row.definition, 'time_overrides': bad if retained_bad_choice else {}}
    if retained_bad_choice:
        saved_preview = h.get('admin', f"/api/series/{saved['id']}/preview")
        omitted = copy.deepcopy(value)
        omitted['definition'].pop('time_overrides')
        inherited = preview(h, omitted, saved)
        assert inherited == saved_preview
        assert inherited['occurrences'] and all(row['occurrence_on'] < autumn for row in inherited['occurrences'])
        [issue] = inherited.get('unresolved_times', [])
        assert (issue['occurrence_on'], issue['field'], issue['time']['kind']) == (autumn, 'start', 'ambiguous')
        response = h.client('admin').post('/api/series/preview', json={'items': [{
            'series_id': saved['id'], 'expected_revision': saved['revision'], 'value': omitted}]})
        assert response.status_code == 200, response.text
        assert response.json()['items'][0].get('unresolved_times', []) == [issue]
        assert save(h, omitted, saved, status=422)['error']['message'] == expected
    proposal = copy.deepcopy(value)
    proposal.update(name='Synthetic autumn proposal', starts_on=autumn, ends_on='2027-11-16')
    proposal['definition'].update(time_overrides={}, days=[{'weekday': 6, 'start_time': '00:30', 'end_time': '02:30'}])
    checked = preview(h, proposal)
    assert checked.get('conflict_check_incomplete', False)
    assert checked.get('unresolved_times', []) == checked.get('invalid_duration_dates', []) == []
    assert {row['occurrence_on'] for row in checked['occurrences']} == {autumn, '2027-11-14'}
    assert [(row['date'], row['other_series_id']) for row in checked['conflicts']] == [('2027-11-14', saved['id'])]
    proposal['definition']['default_person_ids'] = [h.seed['people'][1]]
    assert not preview(h, proposal).get('conflict_check_incomplete', False)

    action = {'kind': 'series.occurrence.cancel', 'target_id': saved['id'], 'expected_revision': saved['revision'],
        'payload': {'occurrence_on': '2027-11-08', 'reason': REASON}}
    assert apply_action(h, action, status=409)['error']['code'] == 'NO_OCCURRENCE'
    action['payload']['occurrence_on'] = autumn
    cancelled = apply_action(h, action)
    assert cancelled['cancelled_occurrence_on'] == autumn
    assert cancelled['record']['definition']['excluded_dates'] == [autumn]
    assert 'undo_command' not in cancelled
    rota = h.command('coordinator', 'workspace.create', {'name': 'Synthetic after cancellation',
        'starts_on': autumn, 'ends_on': '2027-11-16', 'series_ids': [saved['id']]})['workspace']
    assert [row['occurrence_on'] for row in h.detail(rota)['shifts']] == ['2027-11-14']


def future_series(h, start, end, *, corrected=False):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = ZONE
    typ = h.configure('assignment_types', {'name': 'Synthetic dated two-hour duty', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 180, 'default_timing': {'start_time': start, 'end_time': end}}})['record']
    value = candidate(h, 'Synthetic ongoing future duty', weekday=6)
    value.update(starts_on='2026-11-02', ends_on=None, assignment_type_id=typ['id'])
    value['definition'].update(anchor=value['starts_on'], timezone=ZONE,
        days=[{'weekday': 6, 'start_time': start, 'end_time': end}])
    if corrected:
        value['definition']['time_overrides'] = {'2027-11-07': {'start': '2027-11-07T06:30:00Z'}}
    return value


def future_peer(h, typ, overlapping):
    clock = (('2027-11-07T00:30:00-04:00', '2027-11-07T02:30:00-05:00') if overlapping else
             ('2027-11-07T11:00:00-05:00', '2027-11-07T13:00:00-05:00'))
    draft = h.workspace('Synthetic dated booking', '2027-11-07', '2027-11-08')
    return h.shift(draft, *clock, typ=typ, people=[h.seed['people'][0]])['shift_id']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('overlapping', [True, False])
def test_future_explicit_correction_requires_exact_overlap_acknowledgement(h, overlapping):
    autumn = '2027-11-07'
    # The chosen second fold overlaps the other duty by one hour.
    value = future_series(h, '01:30', '03:30', corrected=True)
    shift_id = future_peer(h, value['assignment_type_id'], overlapping)
    checked = preview(h, value)
    assert checked['occurrences'] and all(row['occurrence_on'] < autumn for row in checked['occurrences'])
    assert not checked.get('unresolved_times', []) and not checked.get('conflict_check_incomplete', False)
    if overlapping:
        [conflict] = checked['conflicts']
        assert (conflict['occurrence_on'], conflict['other_shift_id']) == (autumn, shift_id)
        before = state(h)
        refused = save(h, value, status=409)['error']
        assert refused['code'] == 'SERIES_OVERLAP_ACKNOWLEDGEMENT'
        assert refused['details']['conflict_token'] == checked['conflict_token']
        assert state(h) == before
    else:
        assert not checked['conflicts']
    saved = save(h, value, token=checked['conflict_token'] if overlapping else None)['record']
    assert aware(saved['definition']['time_overrides'][autumn]['start']) == aware('2027-11-07T06:30:00Z')


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('peer_kind', ['overlapping', 'disjoint', 'unresolved'])
def test_future_occurrence_undo_rechecks_new_peer_without_an_explicit_time_choice(h, peer_kind):
    autumn = '2027-11-07'
    value = future_series(h, '00:30', '02:30')
    # The spring endpoint needs its own correction, so exclude that one unrelated day.
    value['definition']['excluded_dates'] = ['2027-03-14']
    saved = reviewed(h, value)
    cancelled = apply_action(h, {'kind': 'series.occurrence.cancel', 'target_id': saved['id'],
        'expected_revision': saved['revision'], 'payload': {'occurrence_on': autumn, 'reason': REASON}})
    undo = cancelled['undo_command']
    assert not undo['payload']['value']['definition'].get('time_overrides')
    if peer_kind == 'unresolved':
        peer = copy.deepcopy(value)
        peer['name'] = 'Synthetic ongoing peer with future fold'
        peer['definition']['days'] = [{'weekday': 6, 'start_time': '01:30', 'end_time': '03:30'}]
        reviewed(h, peer)
    else:
        shift_id = future_peer(h, value['assignment_type_id'], peer_kind == 'overlapping')
    reopened = preview(h, undo['payload']['value'], row=cancelled['record'])
    assert all(row['occurrence_on'] < autumn for row in reopened['occurrences'])
    if peer_kind == 'unresolved':
        assert reopened.get('conflict_check_incomplete', False)
        undo['payload']['overlap_acknowledgement'] = reopened['conflict_token']
        assert apply_action(h, undo, status=409)['error']['code'] == 'SERIES_OVERLAP_INCOMPLETE'
        return
    if peer_kind == 'overlapping':
        [conflict] = reopened['conflicts']
        assert (conflict['occurrence_on'], conflict['other_shift_id']) == (autumn, shift_id)
        assert reopened['conflict_token'] != undo['payload']['overlap_acknowledgement']
        assert apply_action(h, undo, status=409)['error']['code'] == 'SERIES_OVERLAP_ACKNOWLEDGEMENT'
        undo['payload']['overlap_acknowledgement'] = reopened['conflict_token']
    else:
        assert reopened['conflicts'] == []
        assert reopened['conflict_token'] == undo['payload']['overlap_acknowledgement']
    restored = apply_action(h, undo)['record']
    assert restored['definition']['excluded_dates'] == ['2027-03-14']
