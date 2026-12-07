"""Proposed closures: sessions whose usual people are all away are listed for review and close only on apply."""
import json
from copy import deepcopy
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.recurrence import closure_proposal
from packages.domain.time import aware, local_midnight
from packages.domain.validation import prepare_assignment_trials
from tests.conftest import TEST_ZONE
from tests.governance_support import identity, second_department
from tests.test_event_calendar import event_row
from tests.test_planning_groups_drafts import integrated, private
from tests.test_schedule_overlaps import published_rota, replacement
from tests.test_series_overlap_api import reviewed
from tests.test_series_reconciliation import materialise


REASON = 'Usual people away for the whole synthetic session'
PRIVATE = 'Confidential synthetic leave note never shown in a proposal'


def series(h, name, weekday, people, service, *, start='08:00', end='12:00', **flags):
    return reviewed(h, s.SeriesInput(name=name, starts_on='2026-10-01', ends_on='2026-11-01',
        assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], definition={
            'timezone': TEST_ZONE, 'anchor': '2026-10-04',
            'days': [{'weekday': weekday, 'start_time': start, 'end_time': end}],
            'service_ids': [h.seed['services'][service]], 'default_person_ids': people,
            'usual_assignees_fixed': True, **flags}).model_dump(mode='json'))


def away_all_week(h, person):
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave',
        'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00',
        'leave_type': 'Annual leave', 'private_reason': PRIVATE})


def leave_display(h, mode):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).leave_reason_display = mode


def changes(h, workspace):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(func.count()).select_from(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace['id']))


def test_proposal_lists_only_all_away_sessions_keeps_cover_lines_unticked_and_closes_only_on_apply(h):
    one, two, three = h.seed['people']
    leave_display(h, 'type')
    cover = h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope={'service_ids': [h.seed['services'][1]]})
    # The retired flag is set on one series: it must still close nothing by itself.
    templates = [series(h, 'Synthetic Monday list', 0, [one], 0, close_when_all_usual_unavailable=True),
                 series(h, 'Synthetic Tuesday list', 1, [two], 1),
                 series(h, 'Synthetic Wednesday list', 2, [one, three], 0)]
    away_all_week(h, one)
    away_all_week(h, two)
    w = h.workspace()
    for row in templates:
        w = materialise(h, row, w)
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    before = h.detail(w)['shifts']
    assert len(before) == 3 and not any(row['cancelled'] for row in before)

    proposal = h.get('coordinator', url)
    by_day = {row['start'].split('T')[0]: row for row in proposal['sessions']}
    assert set(by_day) == {'2026-10-05', '2026-10-06'}  # Wednesday keeps one usual person
    monday, tuesday = by_day['2026-10-05'], by_day['2026-10-06']
    assert not monday['selected']
    assert [(row['kind'], row['minimum']) for row in monday['required_by']] == [('staffing', 1)]
    assert [row['person_id'] for row in monday['away']] == [one]
    assert monday['away'][0]['leave'] == {'type': 'Annual'}
    assert not tuesday['selected']
    assert [(row['rule_id'], row['name'], row['minimum'], row['pooled']) for row in tuesday['required_by'] if row['kind'] == 'cover'] == [
        (cover['id'], cover['name'], 1, False)]
    assert PRIVATE not in json.dumps(proposal)
    # Reading the proposal, the retired flag and the absences close nothing.
    assert h.detail(w)['shifts'] == before
    h.get('staff', url, status=403)

    leave_display(h, 'none')
    hidden = h.get('coordinator', url)
    assert [row['shift_id'] for row in hidden['sessions']] == [row['shift_id'] for row in proposal['sessions']]
    assert all('leave' not in row for session in hidden['sessions'] for row in session['away'])

    counted = changes(h, w)
    applied = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'action': 'cancel', 'reason': REASON,
        'shift_ids': [row['shift_id'] for row in proposal['sessions']]}, revision=h.detail(w)['workspace']['revision'])
    closed = {row['id'] for row in h.detail(w)['shifts'] if row['cancelled']}
    assert closed == {monday['shift_id'], tuesday['shift_id']} and changes(h, w) == counted + 1
    reviewed_shifts = h.get('approver', f"/api/workspaces/{w['id']}")['shifts']
    assert {row['id']: row['cancellation_reason'] for row in reviewed_shifts if row['cancelled']} == dict.fromkeys(closed, REASON)
    assert h.get('coordinator', url)['sessions'] == []

    h.command('coordinator', 'workspace.undo', {'reason': 'Reopen the proposed closures'},
              target=w['id'], revision=applied['workspace']['revision'])
    assert not any(row['cancelled'] for row in h.detail(w)['shifts'])


def test_closing_a_still_required_pooled_session_leaves_the_mandatory_cover_shortfall_in_the_check(h):
    assert_pooled_closure(h, peer=True, minimum=2, gap=True)


@pytest.mark.parametrize('peer,minimum', [(False, 2), (True, 1)])
def test_pooled_obligation_stays_unticked_when_closing_leaves_no_gap(h, peer, minimum):
    assert_pooled_closure(h, peer=peer, minimum=minimum, gap=False)


def assert_pooled_closure(h, *, peer, minimum, gap):
    one, _, three = h.seed['people']
    cover = h.policy({'kind': 'minimum_cover', 'minimum': minimum, 'aggregation': 'service_group'},
                     scope={'service_ids': [h.seed['services'][0]]})
    individual = h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope={'service_ids': [h.seed['services'][0]]})
    template = series(h, 'Synthetic pooled Monday list', 0, [one], 0)
    away_all_week(h, one)
    w = materialise(h, template, h.workspace())
    # A concurrent session of the same clinic keeps the pooled line in force after the close.
    if peer:
        w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[three])['workspace']
    [proposed] = h.get('coordinator', f"/api/workspaces/{w['id']}/closure-proposal")['sessions']
    assert not proposed['selected']
    assert {(row['rule_id'], row['pooled']) for row in proposed['required_by'] if row['kind'] == 'cover'} == {
        (cover['id'], True), (individual['id'], False)}

    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'action': 'cancel', 'reason': REASON,
        'shift_ids': [proposed['shift_id']]}, revision=w['revision'])['workspace']
    checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check the rota after the close'},
                        w['id'], w['revision'])['workspace']['validation']
    gaps = [f for f in checked['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f.get('rule_id') == cover['id']]
    assert bool(gaps) is gap
    assert all(f['severity'] == 'error' and f.get('shift_id') != proposed['shift_id'] for f in gaps)
    assert not any(f.get('rule_id') == individual['id'] for f in checked['findings'])


def closed_and_submitted(h):
    """A draft whose two proposed sessions are closed through the proposal, plus one staffed session, submitted."""
    one, two, three = h.seed['people']
    templates = [series(h, 'Synthetic Monday list', 0, [one], 0), series(h, 'Synthetic Tuesday list', 1, [two], 1)]
    away_all_week(h, one)
    away_all_week(h, two)
    w = h.workspace()
    for row in templates:
        w = materialise(h, row, w)
    w = h.shift(w, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[three])['workspace']
    ids = [row['shift_id'] for row in h.get('coordinator', f"/api/workspaces/{w['id']}/closure-proposal")['sessions']]
    assert len(ids) == 2
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'action': 'cancel', 'reason': REASON,
        'shift_ids': ids}, revision=w['revision'])['workspace']
    return h.lifecycle(w, 'submit')['workspace'], ids


def test_the_approver_reads_every_closed_session_with_its_reason(h):
    w, ids = closed_and_submitted(h)
    read = h.get('approver', '/api/workspaces/' + w['id'])
    assert read['workspace']['status'] == 'submitted'
    closed = {row['id']: row['cancellation_reason'] for row in read['shifts'] if row['cancelled']}
    assert closed == dict.fromkeys(ids, REASON)


def test_proposal_period_is_clamped_to_the_draft_and_must_end_after_it_starts(h):
    w = h.workspace()
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    wide = h.get('coordinator', url + '?starts_on=2026-09-01&ends_on=2026-12-01')
    assert (wide['starts_on'], wide['ends_on'], wide['sessions']) == (w['starts_on'], w['ends_on'], [])
    response = h.client('coordinator').get(url + '?starts_on=2026-10-08&ends_on=2026-10-08')
    assert response.status_code == 422 and response.json()['error']['code'] == 'INVALID_PERIOD'


def test_amendment_excludes_replaced_days_and_keeps_full_overnight_duties(h):
    one = h.seed['people'][0]
    publication = published_rota(h)
    h.publish(replacement(h, publication))
    w = h.workspace('Amendment', base=publication)
    for day, start, end in [(0, '08:00', '12:00'), (2, '22:00', '02:00'), (4, '08:00', '12:00')]:
        w = materialise(h, series(h, f'Synthetic occurrence {day}', day, [one], 0, start=start, end=end), w)
    away_all_week(h, one)
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    result = h.get('coordinator', url)
    assert (result['starts_on'], result['ends_on']) == ('2026-10-04', '2026-10-08')
    assert [(aware(row['start']), aware(row['end'])) for row in result['sessions']] == [
        (aware('2026-10-05T08:00:00+02:00'), aware('2026-10-05T12:00:00+02:00')),
        (aware('2026-10-07T22:00:00+02:00'), aware('2026-10-08T02:00:00+02:00'))]
    assert h.get('coordinator', url + '?starts_on=2026-10-08', status=422)['error']['code'] == 'INVALID_PERIOD'


def test_proposal_uses_the_same_edit_permissions_and_excludes_locked_sessions(h):
    one = h.seed['people'][0]
    away_all_week(h, one)
    w = materialise(h, series(h, 'Synthetic locked occurrence', 0, [one], 0))
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    [shift] = h.get('coordinator', url)['sessions']
    payload = {'workspace_id': w['id'], 'shift_ids': [shift['shift_id']], 'reason': REASON}
    w = h.command('coordinator', 'shift.action', {**payload, 'action': 'lock'}, revision=w['revision'])['workspace']
    assert h.get('coordinator', url)['sessions'] == []
    assert h.command('coordinator', 'shift.action', {**payload, 'action': 'cancel'}, revision=w['revision'], status=409)[
        'error']['code'] == 'ASSIGNMENT_LOCKED'
    h.lifecycle(w, 'archive')
    assert h.get('coordinator', url, status=409)['error']['code'] == 'WORKFLOW_STATE'

    lifecycle = h.workspace('Synthetic lifecycle fixture', '2026-10-11', '2026-10-18')
    lifecycle = h.shift(lifecycle, '2026-10-11T08:00:00+02:00', '2026-10-11T12:00:00+02:00')['workspace']
    url = f"/api/workspaces/{lifecycle['id']}/closure-proposal"
    lifecycle = h.lifecycle(lifecycle, 'submit')['workspace']
    assert h.get('coordinator', url, status=409)['error']['code'] == 'WORKFLOW_STATE'
    lifecycle = h.lifecycle(lifecycle, 'approve', 'approver')['workspace']
    h.lifecycle(lifecycle, 'publish')
    assert h.get('coordinator', url, status=409)['error']['code'] == 'WORKFLOW_STATE'

    sandbox = private(h, role='admin', visibility='shared')
    url = f"/api/workspaces/{sandbox['id']}/closure-proposal"
    assert h.get('coordinator', url, status=403)['error']['code'] == 'DRAFT_OWNER_ONLY'
    assert h.get('admin', url)['sessions'] == []
    workspace, _, _ = integrated(h)
    url = f"/api/workspaces/{workspace['id']}/closure-proposal"
    assert h.get('coordinator', url, status=403)['error']['code'] == 'SESSION_DEFINITION_AUTHORITY'
    assert h.get('admin', url)['sessions'] == []


@pytest.mark.parametrize('source,label', [('catalogue', 'Annual'), ('report', 'Sick'),
    ('legacy_report', None), ('legacy_type', None), ('other_department', None)])
def test_proposal_only_returns_permitted_category_labels_even_for_the_reporter(h, source, label):
    person = h.seed['people'][0]
    identity(h, 'proposal_reader', ['coordinator'], person)
    w = materialise(h, series(h, 'Synthetic privacy occurrence', 0, [person], 0))
    department = second_department(h) if source == 'other_department' else h.seed['department_id']
    note, free_type = 'Synthetic explanation', 'Synthetic uncatalogued text'
    start, end = aware('2026-10-05T08:00:00+02:00'), aware('2026-10-05T12:00:00+02:00')
    if source == 'catalogue':
        away_all_week(h, person)
    else:
        with transaction(h.app.state.engine, write=True) as db:
            report_id = None
            if source in {'report', 'legacy_report'}:
                report = m.RequestRecord(department_id=department, person_id=person, kind='absence_report',
                    start=start, end=end, private_reason=PRIVATE, status='approved',
                    created_by=h.seed['identities']['proposal_reader'],
                    details={'reporter_category': 'sick' if source == 'report' else free_type, 'note': note})
                db.add(report)
                db.flush()
                report_id = report.id
            category_id = None
            if source == 'other_department':
                kind = m.LeaveType(department_id=department, name=free_type, short_code='OTHER')
                db.add(kind)
                db.flush()
                category_id = kind.id
            db.add(m.Availability(department_id=department, person_id=person, kind='approved_leave', start=start, end=end,
                private_reason=PRIVATE, leave_type=free_type, leave_type_id=category_id,
                recorded_by=h.seed['identities']['coordinator'], request_id=report_id))
    for mode in ('none', 'type', 'details'):
        leave_display(h, mode)
        url = f"/api/workspaces/{w['id']}/closure-proposal"
        result = h.get('proposal_reader', url)
        [away] = result['sessions'][0]['away']
        assert away.get('leave') == ({'type': label} if mode != 'none' and label else None)
        assert '_availability_ids' not in away
        assert all(value not in json.dumps(result) for value in (PRIVATE, note, free_type))


def test_blocking_training_and_leave_cover_exactly_the_duty(h):
    person = h.seed['people'][0]
    w = materialise(h, series(h, 'Synthetic training occurrence', 0, [person], 0))
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'
    event_row(h, settings={'blocks_duties': False}, start=start, end=end)
    event_row(h, settings={'blocks_duties': True, 'attendance': 'optional', 'rsvp': True}, start=start, end=end)
    assert h.get('coordinator', url)['sessions'] == []

    event = event_row(h, settings={'blocks_duties': True, 'attendance': 'expected'}, start=start, end=end)
    [proposed] = h.get('coordinator', url)['sessions']
    assert proposed['away'][0]['code'] == 'UNAVAILABLE' and 'leave' not in proposed['away'][0]
    noon = '2026-10-05T10:00:00+02:00'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.EventOccurrence, event['id']).cancelled = True
        leave = m.Availability(department_id=h.seed['department_id'], person_id=person, kind='recorded_leave',
            start=aware(start), end=aware(noon) - timedelta(microseconds=1), private_reason=PRIVATE,
            recorded_by=h.seed['identities']['coordinator'])
        db.add(leave)
        db.flush()
        leave_id = leave.id
    assert h.get('coordinator', url)['sessions'] == []
    event_row(h, settings={'blocks_duties': True, 'attendance': 'expected'}, start=noon, end=end)
    assert h.get('coordinator', url)['sessions'] == []
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Availability, leave_id).end = aware(noon)
    [proposed] = h.get('coordinator', url)['sessions']
    assert 'leave' not in proposed['away'][0]


def test_mandatory_obligations_follow_effective_scope_and_presence_without_mutating_prepared_data(h):
    usual, trainee, absent = h.seed['people']
    scope = {'service_ids': [h.seed['services'][0]], 'start_time': '00:00', 'end_time': '04:00'}
    active = h.policy({'kind': 'minimum_cover', 'minimum': 2, 'when_person_ids': [trainee]}, scope=scope)
    dormant = h.policy({'kind': 'minimum_cover', 'minimum': 1, 'when_person_ids': [absent]}, scope=scope)
    expired = h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope=scope)
    w = materialise(h, series(h, 'Synthetic night occurrence', 0, [usual], 0, start='22:00', end='02:00'))
    away_all_week(h, usual)
    data = h.snapshot(w)
    [shift] = data['shifts']
    definition = shift['type_snapshot']['definition']
    capability = h.seed['supervisor_capability']
    definition['requirements'] = [s.RequirementSegment(minimum=0).model_dump(mode='json')]
    definition['supervision'] = s.Supervision(capability_id=capability, trainees_per_supervisor=2,
        trainee_category_ids=[h.seed['trainee_category']]).model_dump(mode='json')
    data.pop('_draft_type_safety', None)
    [assigned] = shift['participants']
    shift['participants'] = [{**assigned, 'person_id': trainee, 'participation': 'trainee'}]
    next(policy for policy in data['policies'] if policy['id'] == expired['id'])['ends_on'] = '2026-10-06'
    prepared = prepare_assignment_trials(data)
    before = deepcopy(prepared)
    lo, hi = aware(shift['start']), aware(shift['end'])
    [proposal] = closure_proposal(prepared, lo, hi)
    assert not proposal['selected']
    assert {(row['kind'], row['rule_id'], row['minimum']) for row in proposal['required_by']} == {
        ('supervision', None, 1), ('cover', active['id'], 2)}
    assert {row['rule_id'] for row in proposal['required_by']}.isdisjoint({dormant['id'], expired['id']})
    assert prepared == before

    shift['participants'] = []
    [ready] = closure_proposal(data, lo, hi)
    assert ready['selected'] and ready['required_by'] == []


@pytest.mark.parametrize('count_each', [False, True], ids=['plain', 'count-each'])
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_proposal_retains_mandatory_cover_after_a_location_is_reparented(h, count_each):
    from tests.test_draft_catalogue_safety import catalogue, change_place, staffing

    usual = h.seed['people'][0]
    room = catalogue(h, 'locations', h.seed['locations'][0])
    parent = h.configure('locations', {'name': 'Synthetic parent location', 'starts_on': '2020-01-01',
                         'location_type_id': h.seed['location_type'], 'capacity': 2})['record']
    staffing(h, 0, 2)
    scope = {'location_id': parent['id']}
    if count_each:
        scope['conditions'] = {'match': 'all', 'conditions': [
            {'field': 'location_ids', 'op': 'any', 'values': [room['id']], 'count': 'each'}]}
    cover = h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope=scope)
    w = materialise(h, series(h, 'Synthetic reparented occurrence', 0, [usual], 0))
    away_all_week(h, usual)
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    [before] = h.get('coordinator', url)['sessions']
    assert before['selected'] and not before['required_by']

    change_place(h, room, parent_id=parent['id'])
    validation = h.lifecycle(w, 'validate')['workspace']['validation']
    assert any(f['code'] == 'SCOPED_COVERAGE_GAP' and f['rule_id'] == cover['id']
               and f['shift_id'] == before['shift_id'] for f in validation['findings'])
    data = h.snapshot(w)
    assert data['locations'][room['id']]['parent_id'] is None
    [proposed] = h.get('coordinator', url)['sessions']
    assert proposed['shift_id'] == before['shift_id'] and not proposed['selected']
    assert proposed['required_by'] == [{'kind': 'cover', 'rule_id': cover['id'], 'name': cover['name'],
                                       'line': None, 'minimum': 1, 'pooled': False}]

    if count_each:
        from packages.domain.cp_sat import generate

        data['people'] = {usual: data['people'][usual]}
        result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
        coverage, = (row for row in result['objectives'] if row['name'] == 'coverage')
        assert coverage['value'] == 240 and coverage['proven_optimal']
        assert not coverage.get('solver_inconsistency')


def test_proposal_cites_shared_rule_once_and_uses_live_duty_skill_name(h):
    from apps.api.workspace_baselines import _distinct_live_policy

    usual = h.seed['people'][0]
    skill = h.seed['supervisor_capability']
    cover = h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope={'location_id': h.seed['locations'][0]})
    w = materialise(h, series(h, 'Synthetic shared rule occurrence', 0, [usual], 0))
    away_all_week(h, usual)
    data = h.snapshot(w)
    [shift] = data['shifts']
    data.pop('_draft_type_safety', None)
    shift['type_snapshot']['definition']['requirements'] = [s.RequirementSegment(minimum=0,
        capabilities=[{'capability_id': skill, 'minimum': 1}]).model_dump(mode='json')]
    original = next(policy for policy in data['policies'] if policy['id'] == cover['id'])
    data['policies'].append(_distinct_live_policy({**original, '_current_safety_scope': True}))
    data['_current_safety_scope_inputs'] = {'locations': data['locations']}
    data['_duty_capabilities'] = {skill: {**data['capabilities'][skill], 'name': 'Renamed synthetic skill'}}
    before = deepcopy(data)

    [proposed] = closure_proposal(data, aware(shift['start']), aware(shift['end']))

    assert not proposed['selected']
    assert [(row['rule_id'], row['name'], row['minimum']) for row in proposed['required_by']] == [
        (None, 'Renamed synthetic skill', 1), (cover['id'], cover['name'], 1)]
    assert data == before


def test_adjacent_or_overlapping_leave_has_a_label_only_if_the_category_is_shared(h):
    person = h.seed['people'][0]
    w = materialise(h, series(h, 'Synthetic combined leave occurrence', 0, [person], 0))
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    leave_display(h, 'type')
    payload = {'person_id': person, 'kind': 'recorded_leave', 'leave_type': 'Annual leave', 'private_reason': PRIVATE}
    middle = '2026-10-05T10:00:00+02:00'
    h.command('coordinator', 'availability.record', {**payload, 'start': '2026-10-05T08:00:00+02:00', 'end': middle})
    second = h.command('coordinator', 'availability.record', {**payload, 'start': middle,
        'end': '2026-10-05T12:00:00+02:00'})['record']

    def shown():
        [proposal] = h.get('coordinator', url)['sessions']
        [away] = proposal['away']
        return away.get('leave')

    assert shown() == {'type': 'Annual'}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Availability, second['id']).start = aware(middle) - timedelta(minutes=10)
    assert shown() == {'type': 'Annual'}
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Availability, second['id'])
        row.kind, row.leave_type_id = 'external_commitment', None
    assert shown() is None


def test_narrow_read_keeps_concurrent_peers_without_loading_unrelated_duties_or_scoring(h, monkeypatch):
    from apps.api import snapshots
    from apps.api.services import fairness, wishes
    from packages.domain import input_manifest

    person = h.seed['people'][0]
    away_all_week(h, person)
    w = materialise(h, series(h, 'Synthetic morning occurrence', 0, [person], 0))
    [morning] = h.detail(w)['shifts']
    morning_end = aware(morning['end'])
    w = materialise(h, series(h, 'Synthetic later occurrence', 2, [person], 0), w)
    peer = h.shift(w, (morning_end - timedelta(hours=2)).isoformat(),
                   (morning_end + timedelta(hours=2)).isoformat(), people=[])['shifts'][0]
    captured = []
    acquire = snapshots.workspace_shifts

    def observe(db, workspace_id, **kwargs):
        rows = acquire(db, workspace_id, **kwargs)
        captured.append((kwargs['window'], {row['id'] for row in rows}))
        return rows

    def unused(*args, **kwargs):
        pytest.fail('A closure read used a scoring or manifest input')

    monkeypatch.setattr(snapshots, 'workspace_shifts', observe)
    monkeypatch.setattr(fairness, 'prepare_history_window', unused)
    monkeypatch.setattr(wishes, 'snapshot_wishes', unused)
    monkeypatch.setattr(input_manifest, 'manifest', unused)
    url = f"/api/workspaces/{w['id']}/closure-proposal?starts_on=2026-10-05&ends_on=2026-10-06"
    [proposed] = h.get('coordinator', url)['sessions']
    assert captured == [((local_midnight(date(2026, 10, 5), TEST_ZONE), morning_end),
                         {proposed['shift_id'], peer['id']})]


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_coverage_window_reads_database_sessions_and_ignores_whole_rota_edit_inputs(h):
    from apps.api import snapshots

    draft = h.workspace()
    inside = h.shift(draft, people=[])
    outside_service = h.configure('services', {'name': 'Outside coverage window',
        'starts_on': draft['starts_on']})['record']['id']
    outside = h.command('coordinator', 'shift.create', {
        'workspace_id': draft['id'], 'assignment_type_id': h.seed['type'],
        'location_id': h.seed['locations'][0], 'service_ids': [outside_service],
        'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00',
    }, revision=inside['workspace']['revision'])
    window = (aware('2026-10-04T08:00:00+02:00'), aware('2026-10-04T12:00:00+02:00'))
    options = dict(include_objectives=False, include_fairness=False, include_manifest=False)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        edit_sources = {}
        complete = snapshots.domain_snapshot(db, workspace, edit_sources=edit_sources, **options)
        assert set(complete['focus_ids']) == {inside['shift_id'], outside['shift_id']}
        assert outside_service in complete['services']
        db.info['_prepared_shift_edit'] = (workspace.id, [
            row for row in complete['shifts'] if row['id'] == outside['shift_id']])
        bounded = snapshots.domain_snapshot(db, workspace, edit_sources=edit_sources,
                                            coverage_window=window, **options)
    assert bounded['focus_ids'] == [inside['shift_id']]
    assert outside_service not in bounded['services']
