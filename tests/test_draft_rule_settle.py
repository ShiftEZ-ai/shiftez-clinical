from copy import deepcopy
from datetime import datetime, timedelta, timezone
from random import Random
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import main as api_main, models as m
from apps.api.db import transaction
from apps.api.services import planning
from apps.api.snapshots import domain_snapshot
from apps.worker.main import process_one
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, NEVER_OVERRIDDEN, safety_rule
from packages.domain import validation
from packages.domain.draft_assignment_rules import _DEFERRED_LIMITS, defer_draft_assignment_rule
from packages.domain.validation_scope import assignment_scope, evaluate_assignments
from .clock_support import freeze_clock
from .test_be18_command_latency import edit, optional_type, worker_up
from .test_be_wave4_draft_actions import edit_command, supervised_type
from .test_bulk import preview as bulk_preview
from .test_fill_options import options
from .test_gen_fix_d65 import swap_payload
from .test_governed_leadership import activate, line as lead_line, proposal as lead_proposal
from .test_resources_calendars import attach, calendar, pool, typ as resource_type


BACKENDS = ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)]
QUOTA = {'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
         'metric': 'duties', 'comparison': 'maximum', 'amount': 1}


def test_explicit_draft_assignment_allowlist_keeps_all_safety_kinds_synchronous():
    assert ALWAYS_MANDATORY_KINDS <= NEVER_OVERRIDDEN
    assert not (NEVER_OVERRIDDEN & _DEFERRED_LIMITS.keys())
    for kind in NEVER_OVERRIDDEN:
        definition = {'rule': {'kind': kind, 'maximum': 1, 'hours': 1}, 'severity': 'mandatory'}
        assert safety_rule(definition)
        assert not defer_draft_assignment_rule(definition)
    for rule in ({'kind': 'max_hours', 'hours': 0}, {'kind': 'max_duties', 'maximum': 0},
                 {**QUOTA, 'amount': 0}, {'kind': 'max_duties', 'maximum': 1, 'group_by': 'supervisor'},
                 {'kind': 'unknown_rule', 'maximum': 1}):
        assert not defer_draft_assignment_rule({'rule': rule, 'severity': 'mandatory'})
    assert not defer_draft_assignment_rule({'rule': QUOTA, 'severity': 'mandatory'}, quota_amount=0)


def person_for(shift, person, **fields):
    return {'person_id': person, 'start': shift['start'], 'end': shift['end'], **fields}


@pytest.mark.parametrize(('kind', 'code', 'settings'), [
    ('max_hours', 'MAX_HOURS', {'hours': 6}),
    ('max_duties', 'MAX_DUTIES', {'maximum': 1, 'group_by': 'weekday'}),
    ('block_quota', 'QUOTA_ABOVE_MAXIMUM', QUOTA),
    ('max_consecutive_days', 'CONSECUTIVE_DAYS', {'maximum': 1}),
    ('max_consecutive_weekends', 'CONSECUTIVE_WEEKENDS', {'maximum': 1}),
    ('travel_buffer', 'TRAVEL_BUFFER', {'minutes': 60}),
])
def test_only_hand_save_defers_the_limit_and_candidates_still_block(h, kind, code, settings):
    person = h.seed['people'][0]
    if kind == 'travel_buffer':
        settings = {**settings, 'from_location_id': h.seed['locations'][0], 'to_location_id': h.seed['locations'][1]}
    policy = h.policy({'kind': kind, **settings}, {'person_id': person})
    typ = optional_type(h)
    weekend = kind == 'max_consecutive_weekends'
    same_day = kind == 'travel_buffer' or settings.get('group_by') == 'weekday'
    first_day = 9 if weekend else 5
    last_day = 16 if weekend else first_day + int(not same_day)
    starts, ends = ('12:30', '16:30') if same_day else ('08:00', '12:00')
    w = h.workspace(end='2026-10-19' if weekend else '2026-10-11')
    w = h.shift(w, f'2026-10-{first_day:02d}T08:00:00Z', f'2026-10-{first_day:02d}T12:00:00Z',
                people=[person], typ=typ)['workspace']
    w = h.shift(w, f'2026-10-{last_day:02d}T{starts}:00Z', f'2026-10-{last_day:02d}T{ends}:00Z',
                people=[], location=int(kind == 'travel_buffer'), typ=typ)['workspace']
    shift = h.detail(w)['shifts'][-1]
    worker_up(h)
    filled = options(h, w, shift['id'])
    [candidate] = [row for row in filled['candidates'] if row['person_id'] == person]
    assert (candidate['status'], candidate['fills'], candidate['override_allowed']) == ('blocked', False, False)
    assert any(f['code'] == code and f['rule_id'] == policy['id'] for f in candidate['findings'])
    participants = [person_for(shift, person)]
    preview = h.client('coordinator').post('/api/planner/preview', json=edit_command(w, shift, participants))
    assert preview.status_code == 422 and any(f['code'] == code for f in preview.json()['error']['details']['findings'])
    reply = edit(h, w, shift, participants, expected_fingerprint=filled['assignment_stamp'])
    assert reply['health']['checked'] is False
    assert process_one(h.app.state.engine)
    saved = h.detail(reply['workspace'])['workspace']['validation']
    assert not saved.get('scope')
    assert any(f['code'] == code and f['rule_id'] == policy['id'] for f in saved['findings'])


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
def test_draft_save_settles_duty_limit(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': person})
    typ = optional_type(h)
    w = h.shift(h.workspace(), '2026-10-05T08:00:00Z', '2026-10-05T12:00:00Z', people=[person], typ=typ)['workspace']
    w = h.shift(w, '2026-10-06T08:00:00Z', '2026-10-06T12:00:00Z', people=[], typ=typ)['workspace']
    shift = h.detail(w)['shifts'][-1]
    worker_up(h)
    saved = edit(h, w, shift, [person_for(shift, person)])
    w = saved['workspace']
    assert saved['health']['checked'] is False
    assert w['undo_change_id']
    assert h.lifecycle(w, 'submit', status=409)['error']['code'] == 'CHECK_NOT_CURRENT'
    for state, action, role in [('submitted', 'approve', 'approver'), ('approved', 'publish', 'coordinator')]:
        review_state(h, w, state)
        assert h.lifecycle(w, action, role, status=409)['error']['code'] == 'CHECK_NOT_CURRENT'
    review_state(h, w, 'draft')
    assert process_one(h.app.state.engine)
    current = h.detail(w)
    assert current['workspace']['revision'] == w['revision']
    assert current['workspace']['undo_edit']['revision'] == w['revision']
    assert current['workspace']['undo_edit']['id'] == w['undo_change_id']
    fix_list = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")
    [cause] = [c for c in fix_list['causes'] if any(f['code'] == 'MAX_DUTIES' for f in c['evidence'])]
    assert cause['level'] == 'must' and cause['new'] and not cause['acknowledgeable']
    assert 'undo the edit' in cause['sentence']
    assert person in cause['person_ids']
    with transaction(h.app.state.engine) as db:
        check = db.get(m.Workspace, w['id']).validation
        assert set(check['fix_list_state']['assignment_limits'].values()) == {w['undo_change_id']}
        assert cause['id'] in check['fix_list_delta']['new']
    assert fix_list['summary']['submit_blocked']
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    refused = h.command('coordinator', 'workspace.submit', {'reason': 'Try to accept the gap',
        'acknowledgements': [{'cause_id': cause['id'], 'reason': 'Try to proceed with a known gap'}]},
        w['id'], w['revision'], status=422)['error']
    assert 'undo the edit' in refused['message']
    for state, action, role in [('submitted', 'approve', 'approver'), ('approved', 'publish', 'coordinator')]:
        review_state(h, w, state)
        refused = h.lifecycle(w, action, role, status=422)['error']
        assert refused['code'] == 'VALIDATION_FAILED'
        assert any(f['code'] == 'MAX_DUTIES' for f in refused['details']['findings'])
    review_state(h, w, 'draft')
    undone = h.command('coordinator', 'workspace.undo', {'undo_of': w['undo_change_id'],
        'reason': 'Undo the extra assignment'}, w['id'], w['revision'])['workspace']
    assert process_one(h.app.state.engine)
    assert h.publish(undone)['workspace']['status'] == 'published'


def review_state(h, w, state):
    # Exercise each guard even though the normal draft submit prevents reaching the review states.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        row.status = state
        row.submitted_fingerprint = domain_snapshot(db, row)['fingerprint'] if state != 'draft' else None


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
@pytest.mark.parametrize(('case', 'code'), [
    ('restriction', 'RESTRICTION'), ('min_rest', 'MIN_REST'), ('forbidden_transition', 'FORBIDDEN_TRANSITION'),
    ('supervision_limit', 'SUPERVISOR_SCOPED_CAPACITY'), ('maximum_participants', 'SCOPED_PARTICIPANT_LIMIT'),
    ('team_lead_requirement', 'LEAD_GAP'), ('max_consecutive_duty_days', 'CONSECUTIVE_DUTY_DAYS'),
    ('rest_after_duty_run', 'REST_AFTER_DUTY_RUN'), ('zero_hours', 'MAX_HOURS'), ('zero_duties', 'MAX_DUTIES'),
    ('zero_quota', 'QUOTA_ABOVE_MAXIMUM'), ('supervisor_count', 'SUPERVISOR_REQUIRED'),
    ('overlap', 'TIME_OVERLAP'), ('locked', 'ASSIGNMENT_LOCKED'), ('outside', 'OUTSIDE_WORKSPACE'),
])
def test_seeded_refusal_bytes_match_the_full_admission_oracle(h, monkeypatch, case, code):
    freeze_clock(monkeypatch, datetime(2026, 10, 4, tzinfo=timezone.utc))
    rng = Random(f'draft-assignment:{case}')
    person, peer = rng.sample(h.seed['people'], 2)
    typ = optional_type(h)
    scope = {'person_id': person}
    day = datetime(2026, 10, 5, rng.randrange(7, 10), tzinfo=timezone.utc)
    other_day = day + (timedelta(hours=1) if case == 'overlap' else
                       timedelta(days=2 if case == 'rest_after_duty_run' else 1))
    if case == 'supervision_limit':
        typ, person, peer = supervised_type(h)
        scope = {'person_id': peer}
    rule_settings = {
        'supervision_limit': {'mode': 'capacity', 'maximum': 0}, 'min_rest': {'hours': 24},
        'forbidden_transition': {'from_type_ids': [typ], 'to_type_ids': [typ]},
        'max_consecutive_duty_days': {'assignment_type_ids': [typ], 'maximum': 1},
        'rest_after_duty_run': {'assignment_type_ids': [typ], 'run_days': 1, 'hours': 48},
        'maximum_participants': {'maximum': 1}, 'restriction': {},
        'zero_hours': {'kind': 'max_hours', 'hours': 0}, 'zero_duties': {'kind': 'max_duties', 'maximum': 0},
        'zero_quota': {**QUOTA, 'amount': 0}, 'supervisor_count': {'kind': 'max_duties', 'maximum': 1, 'group_by': 'supervisor'},
    }
    if case.startswith('zero_') or case in {'restriction', 'supervisor_count'}:
        first_people = []
    else:
        first_people = [person] if case != 'supervision_limit' else []
    if case == 'restriction':
        rule_settings[case]['weekdays'] = [other_day.weekday()]
    if case == 'team_lead_requirement':
        activate(h, lead_proposal(h, [lead_line(typ)]))
    elif case in rule_settings:
        h.policy({'kind': case, **rule_settings[case]}, {} if case == 'maximum_participants' else scope)
    # Exercise mixed refusals too: if a retained problem refuses the edit, retain the deferred finding in its reply.
    h.policy({'kind': 'max_hours', 'hours': 4.5 if case == 'overlap' else 6}, {'person_id': person})
    w = h.shift(h.workspace(), day.isoformat(), (day + timedelta(hours=4)).isoformat(), people=first_people,
                typ=optional_type(h) if case in {'supervision_limit', 'team_lead_requirement'} else typ)['workspace']
    other_people = []
    if case in {'maximum_participants', 'supervision_limit', 'team_lead_requirement'}:
        other_people = [person_for({'start': other_day.isoformat(), 'end': (other_day + timedelta(hours=4)).isoformat()}, peer,
                                   **({'team_lead': True} if case == 'team_lead_requirement' else
                                      {'participation': 'supervisor'} if case == 'supervision_limit' else {}))]
    w = h.shift(w, other_day.isoformat(), (other_day + timedelta(hours=4)).isoformat(), people=other_people, typ=typ)['workspace']
    target = h.detail(w)['shifts'][-1]
    if case == 'locked':
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [target['id']],
            'action': 'lock', 'reason': 'Lock the seeded duty'}, revision=w['revision'])['workspace']
    additional = person_for(target, person, **({'participation': 'trainee', 'supervisor_person_id': peer}
                                             if case == 'supervision_limit' else {}))
    participants = [*target['participants'], additional] if case != 'team_lead_requirement' else []
    value = edit_command(w, target, participants)
    value['payload'].pop('override_reason')
    if case == 'outside':
        value['payload'].update(start='2026-10-11T08:00:00Z', end='2026-10-11T12:00:00Z', participants=[])
    worker_up(h)
    before = h.detail(w)
    # Freeze only the API's opaque request ID so the complete HTTP bodies can be compared verbatim.
    monkeypatch.setattr(api_main, 'secrets', SimpleNamespace(token_hex=lambda n: '0' * (2 * n)))
    def save():
        return h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=value)
    with monkeypatch.context() as full:
        full.setattr(planning, 'assignment_check_scope', lambda *_: None)
        expected = save()
    actual = save()
    error = actual.json()['error']
    codes = {error['code'], *(f['code'] for f in (error.get('details') or {}).get('findings', []))}
    assert actual.status_code == (409 if case == 'locked' else 422)
    assert (actual.status_code, actual.content) == (expected.status_code, expected.content)
    assert code in codes
    if case in {'min_rest', 'maximum_participants', 'overlap'}:
        assert 'MAX_HOURS' in codes
    assert h.detail(w) == before
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Job.id).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation')) is None


def test_minimum_cover_is_reported_synchronously_and_still_blocks_submission(h):
    rule = h.policy({'kind': 'minimum_cover', 'minimum': 1})
    w = h.shift(h.workspace(), typ=optional_type(h))['workspace']
    shift = h.detail(w)['shifts'][0]
    worker_up(h)
    saved = edit(h, w, shift, [])
    # Existing open-place behavior allows removing people and reports the safety finding in the save reply.
    assert any(f['code'] == 'SCOPED_COVERAGE_GAP' and f['rule_id'] == rule['id']
               for f in saved['delta']['findings']['items'])
    assert process_one(h.app.state.engine)
    refused = h.lifecycle(saved['workspace'], 'submit', status=422)['error']
    assert any(f['code'] == 'SCOPED_COVERAGE_GAP' and f['rule_id'] == rule['id'] for f in refused['details']['findings'])


def test_scoped_admission_keeps_setup_and_quota_integrity_and_preserves_the_snapshot(h, monkeypatch):
    person = h.seed['people'][0]
    h.policy(QUOTA, {'person_id': person})
    cap = h.policy({'kind': 'max_hours', 'hours': 1, 'window': 'day'}, {'person_id': person})
    attach(h, calendar(h, week=[]), location=1)
    resource = resource_type(h, pool(h), requirements=[])['id']
    w = h.shift(h.workspace(), people=[person], typ=resource)['workspace']
    w = h.shift(w, people=[], typ=resource)['workspace']
    w = h.shift(w, people=[], location=1, typ=resource)['workspace']
    data = h.snapshot(w)
    data['quota_context']['complete'] = False
    # The zero ceiling shares the positive rule's counting inputs and is visited second.
    zero = deepcopy(next(policy for policy in data['policies'] if policy['id'] == cap['id']))
    zero['id'] = str(uuid4())
    zero['definition']['rule']['hours'] = 0
    data['policies'].append(zero)
    original = deepcopy(data)
    scope = assignment_scope(data, [], data['shifts'])
    full = evaluate_assignments(data, scope)
    measure_hours = validation._max_hours_observations
    def zero_only(data, rule, *args):
        assert rule['hours'] == 0, 'Measuring a positive hours limit belongs to settle'
        return measure_hours(data, rule, *args)
    monkeypatch.setattr(validation, '_max_hours_observations', zero_only)
    reduced = evaluate_assignments(data, scope, draft_assignment_save=True)
    assert data == original
    assert not full['quota_report']['complete'] and not reduced['quota_report']['complete']
    assert reduced['findings'] == [f for f in full['findings'] if f['rule_id'] != cap['id']]
    assert any(f['code'] == 'MAX_HOURS' and f['rule_id'] == zero['id'] for f in reduced['findings'])
    assert {'CALENDAR_CLOSED', 'POOLED_RESOURCE_CAPACITY', 'QUOTA_CONTEXT_MISSING'} <= {f['code'] for f in reduced['findings']}


def test_removing_an_assignment_defers_a_positive_quota_minimum(h):
    person, replacement = h.seed['people'][:2]
    h.policy({**QUOTA, 'comparison': 'minimum'}, {'person_id': person})
    w = h.shift(h.workspace(), people=[person], typ=optional_type(h))['workspace']
    shift = h.detail(w)['shifts'][0]
    worker_up(h)
    filled = options(h, w, shift['id'], replace_assignment_id=shift['participants'][0]['id'])
    [candidate] = [row for row in filled['candidates'] if row['person_id'] == replacement]
    assert (candidate['status'], candidate['fills'], candidate['override_allowed']) == ('blocked', False, False)
    assert any(f['code'] == 'QUOTA_BELOW_MINIMUM' for f in candidate['findings'])
    saved = edit(h, w, shift, [])
    assert saved['health']['checked'] is False
    assert process_one(h.app.state.engine)
    fix_list = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")
    [cause] = [c for c in fix_list['causes'] if any(f['code'] == 'QUOTA_BELOW_MINIMUM' for f in c['evidence'])]
    assert cause['level'] == 'must' and cause['new'] and not cause['acknowledgeable']


@pytest.mark.parametrize('path', ['published', 'swap'])
def test_other_assignment_paths_still_check_positive_workload_limits_in_the_request(h, path):
    person, peer = h.seed['people'][:2]
    cap = h.policy({'kind': 'max_hours', 'hours': 6}, {'person_id': person})
    w = h.shift(h.workspace(), '2026-10-05T08:00:00Z', '2026-10-05T12:00:00Z', people=[person])['workspace']
    w = h.shift(w, '2026-10-06T08:00:00Z', '2026-10-06T12:00:00Z', people=[peer])['workspace']
    if path == 'published':
        publication = h.publish(w)['publication_id']
        w = h.workspace(base=publication)
    elif path == 'swap':
        w = h.shift(w, '2026-10-07T08:00:00Z', '2026-10-07T10:00:00Z', people=[person])['workspace']
    worker_up(h)
    before = h.detail(w)
    target = before['shifts'][1]
    if path == 'swap':
        refused = h.command('coordinator', 'draft.swap', swap_payload(w, target, before['shifts'][2]),
                            revision=w['revision'], status=422)['error']
    else:
        refused = edit(h, w, target, [person_for(target, person)], status=422)['error']
    assert any(f['code'] == 'MAX_HOURS' and f['rule_id'] == cap['id'] for f in refused['details']['findings'])
    assert h.detail(w) == before
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Job.id).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation')) is None


def test_bulk_apply_refuses_a_positive_workload_limit_synchronously(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 4, tzinfo=timezone.utc))
    tag = h.configure('tags', {'name': 'Synthetic workload cap', 'labels': ['people']})['record']['name']
    person = h.seed['people'][0]
    cap = h.policy({'kind': 'max_hours', 'hours': 2}, {'tags': [tag]})
    w = h.shift(h.workspace(), people=[person])['workspace']
    row = next(row for row in h.get('admin', '/api/catalogues')['people'] if row['id'] == person)
    command = {'item_kind': 'catalogue.update', 'common': {'catalogue': 'people'}, 'reason': 'Bulk workload check',
               'items': [{'target_id': person, 'expected_revision': row['revision'],
                          'changes': [{'field': 'tags', 'how': 'add', 'value': [tag]}]}]}
    worker_up(h)
    checked = bulk_preview(h, 'admin', command)
    assert any(f['code'] == 'MAX_HOURS' and f['rule_id'] == cap['id'] for f in checked['warnings'])
    refused = h.command('admin', 'bulk.apply', command, expected_fingerprint=checked['source_fingerprint'], status=409)
    assert refused['error']['code'] == 'MAX_HOURS'
    with transaction(h.app.state.engine) as db:
        assert tag not in db.get(m.Person, person).tags
        assert db.scalar(select(m.Job.id).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation')) is None
