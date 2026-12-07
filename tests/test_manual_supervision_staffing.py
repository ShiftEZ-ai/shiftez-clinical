"""Manual plans name the exact supervisor the ordinary write will validate."""
import copy
import sys
import uuid
from unittest.mock import ANY

import pytest
from sqlalchemy import event, select

from apps.api.db import transaction
from apps.api import models as m
from apps.api.services import staffing, issues
from packages.contracts import schemas as s
from packages.domain.validation import evaluate, index_person_rows
from packages.domain.time import aware
from .test_fill_options import options
from .test_planner_why import why
from .governance_support import identity

START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'


@pytest.fixture(autouse=True)
def no_native_model(monkeypatch):
    from ortools.sat.python import cp_model
    def forbidden(*args, **kwargs):
        pytest.fail('Manual staffing LIGHT tests must never construct a native model or solver')
    monkeypatch.setattr(cp_model, 'CpModel', forbidden)
    monkeypatch.setattr(cp_model, 'CpSolver', forbidden)


def world(h):
    trainee, supervisor, other = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee,
        'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Manual supervised clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 2, 'require_pairing': True}}})['record']
    w = h.shift(h.workspace(), typ=typ['id'], people=[supervisor])['workspace']
    data = h.snapshot(w)
    return w, data, data['shifts'][0], trainee, supervisor, other


def checked(data, shift, trainee, **kwargs):
    before = copy.deepcopy(data)
    rows, _ = staffing.check_people(data, shift, None, {trainee}, **kwargs)
    assert data == before, 'Decision support never changes any roster or recorded association'
    return rows[0]


def trial(data, shift, proposal):
    return {**data, 'shifts': [dict(row, participants=[*row['participants'], {
        **proposal, 'id': 'trial', 'shift_id': shift['id']}]) if row['id'] == shift['id'] else row for row in data['shifts']]}


def command_for(w, shift, proposal):
    participants = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in shift['participants']]
    return {'kind': 'shift.update', 'expected_revision': w['revision'], 'payload': {
        **{k: shift[k] for k in ('assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')},
        'workspace_id': w['id'], 'shift_id': shift['id'], 'participants': [*participants, proposal]}}


def test_missing_association_blocks_but_manual_plan_and_exact_write_pass(h):
    w, data, shift, trainee, supervisor, _ = world(h)
    missing = {'person_id': trainee, 'start': START, 'end': END, 'participation': 'staff', 'overtime': False}
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in evaluate(trial(data, shift, missing))['findings']}
    row = checked(data, shift, trainee)
    assert row['status'] == 'ok' and row['fills']
    proposal = row['supervision']['proposal']
    assert proposal['supervisor_person_id'] == supervisor
    assert evaluate(trial(data, shift, proposal))['valid']
    assert s.StaffingSupervisionPlan.model_validate(row['supervision'])
    original = h.detail(w)
    offered = next(r for r in options(h, w, shift['id'])['candidates'] if r['person_id'] == trainee)
    assert offered['supervision'] == row['supervision'] and h.detail(w) == original
    command = command_for(w, shift, proposal)
    preview = h.client('coordinator').post('/api/planner/preview', json=command)
    assert preview.status_code == 200 and preview.json()['validation']['valid'], preview.text
    done = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())},
        json={**command, 'expected_fingerprint': preview.json()['source_fingerprint']})
    assert done.status_code == 200 and done.json()['validation']['valid'], done.text
    saved = h.detail(done.json()['workspace'])['shifts'][0]['participants']
    assert next(p for p in saved if p['person_id'] == trainee)['supervisor_person_id'] == supervisor
    assert next(p for p in saved if p['person_id'] == supervisor) == original['shifts'][0]['participants'][0]


def test_replace_prepared_trials_match_fresh_verdicts_and_leave_the_snapshot_intact(h, monkeypatch):
    w, _, shift, trainee, supervisor, old = world(h)
    h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1})
    quota = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 0,
                      'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_id': trainee})
    data = h.snapshot(w)
    shift = data['shifts'][0]
    seat = {**shift['participants'][0], 'person_id': old, 'id': m.uid()}
    shift['participants'].append(seat)
    alternate = m.uid()
    data['people'][alternate] = {**data['people'][old], 'id': alternate, 'display_name': 'Synthetic candidate'}
    for name in ('memberships', 'eligibilities'):
        data[name].extend([{**row, 'id': m.uid(), 'person_id': alternate}
                           for row in data[name] if row['person_id'] == old])
    original = copy.deepcopy(data)
    monkeypatch.setattr(staffing, 'domain_snapshot', lambda *args, **kwargs: data)
    request = {'replace_assignment_id': seat['id']}
    prepared = options(h, w, shift['id'], **request)['candidates']
    assert data == original

    def fresh(view, **kwargs):
        view = {key: value for key, value in view.items() if key not in {
            '_trial_boundary_inputs', '_participation_cache', '_assignment_presence_cache',
            '_reuse_supervision_commitments'}}
        if '_partial' in view:
            view['_partial'] = {key: value for key, value in view['_partial'].items() if key != 'setup_cache'}
        return evaluate(view, **{key: value for key, value in kwargs.items() if key not in {'trial_cache', 'session_cache'}})

    monkeypatch.setattr(staffing, 'evaluate', fresh)
    assert options(h, w, shift['id'], **request)['candidates'] == prepared
    assert data == original
    assert [row['person_id'] for row in prepared] == [alternate, trainee]
    preferred, blocked = prepared
    assert preferred['status'] == 'ok'
    assert blocked['status'] == 'blocked' and not blocked['fills']
    proposal = blocked['supervision']['proposal']
    assert proposal['supervisor_person_id'] == supervisor
    removal = {**data, 'shifts': [{**shift, 'participants': [p for p in shift['participants'] if p is not seat]}]}
    checked = evaluate(trial(removal, removal['shifts'][0], proposal))
    assert not checked['valid'] and any(f['rule_id'] == quota['id'] for f in checked['findings'])


@pytest.mark.parametrize('staff_on_peer', [True, False], ids=['peer-retained', 'peer-omitted'])
def test_weekly_cover_on_fixed_supervised_duties_matches_fresh_replacement_trials(h, monkeypatch, staff_on_peer):
    from packages.domain.feasibility import compare_findings
    from packages.domain.validation import participation_for
    from .test_source_parity_staffing import policy, tree

    w, _, target, trainee, supervisor, staff = world(h)
    result = h.shift(w, start='2026-10-06T08:00:00+03:00', end='2026-10-06T12:00:00+03:00',
                     people=[staff] if staff_on_peer else [], typ=target['assignment_type_id'])
    data = h.snapshot(result['workspace'])
    target, peer = data['shifts']
    data['organisation']['week_start'] = 6
    substitute, outgoing = m.uid(), m.uid()
    for pid, original, name in ((substitute, trainee, 'Candidate B'), (outgoing, staff, 'Outgoing')):
        data['people'][pid] = {**data['people'][original], 'id': pid, 'display_name': name}
        for key in ('memberships', 'eligibilities'):
            data[key].extend([{**row, 'id': m.uid(), 'person_id': pid}
                              for row in data[key] if row['person_id'] == original])
    data['people'][staff]['display_name'] = 'Candidate A'
    seat = {**target['participants'][0], 'id': m.uid(), 'person_id': outgoing}
    target['participants'].append(seat)
    for shift in (target, peer):
        shift['series_snapshot'] = {'definition': {
            'usual_assignees_fixed': True, 'default_person_ids': [supervisor, staff, outgoing]}}
    # The higher tier has a structural opening on the peer duty only. Neither replacement fills it.
    data['availability'].append({'id': m.uid(), 'person_id': trainee, 'kind': 'actual_absence',
                                 'start': target['start'], 'end': target['end']})
    rule = policy(data, {'kind': 'minimum_cover', 'minimum': 1, 'when_person_ids': [staff, substitute],
                         'selection_period': 'week', 'selection_order': [tree('person_ids', trainee),
                                                                         tree('person_ids', supervisor)]})
    data['policies'] = [rule]
    before = copy.deepcopy(data)
    index = staffing.people_index(data)
    monkeypatch.setattr(staffing, 'people_index', lambda _: index)
    rows, slot = staffing.check_people(data, target, seat, {staff, substitute})
    assert [row['person_id'] for row in rows] == [staff, substitute]

    a, b = aware(peer['start']), aware(peer['end'])
    assert index['fast']['_participation_cache'][(trainee, peer['id'], a, b)] == 'trainee'
    assert participation_for(index['fast'], trainee, peer, a, b) == participation_for(data, trainee, peer, a, b)
    baseline = evaluate(data, explain_findings=False)
    removal = {**data, 'shifts': [{**target, 'participants': target['participants'][:1]}, peer]}
    for row in rows:
        proposal = (row.get('supervision') or {}).get('proposal') or {**slot, 'person_id': row['person_id']}
        evaluated = evaluate(trial(removal, target, proposal), explain_findings=False)
        expected = compare_findings(baseline, evaluated, severities=('error', 'warning'))['new_or_worse_findings']
        assert [(f['code'], f['shift_id']) for f in expected] == [('SCOPED_COVERAGE_GAP', target['id'])]
        assert row['status'] == 'blocked' and not row['fills'], row
        fields = ('code', 'severity', 'rule_id', 'detail', 'start', 'end')
        assert [{k: f[k] for k in fields} for f in row['findings']] == [{k: f[k] for k in fields} for f in expected]
    assert rows[1]['supervision']['proposal']['supervisor_person_id'] == supervisor
    assert data == before


@pytest.mark.parametrize('pairing_only', [True, False], ids=['choices', 'whole-rota'])
def test_staffing_supervision_cannot_accept_an_empty_measure(h, monkeypatch, pairing_only):
    _, data, shift, trainee, supervisor, _ = world(h)
    finding = {'code': 'SUPERVISOR_SCOPED_CAPACITY', 'severity': 'error', 'rule_id': None,
               'shift_id': shift['id'], 'person_id': supervisor, 'start': START, 'end': END,
               'message': 'Supervisor capacity could not be measured', 'detail': {'maximum': 2, 'scheduled': None}}

    def checked_trial(source, **kwargs):
        result = evaluate(source, **kwargs)
        if bool(source.get('_partial')) == pairing_only:
            field = 'session_findings' if pairing_only else 'findings'
            result = {**result, field: [*result[field], finding]}
        return result

    monkeypatch.setattr(staffing, 'evaluate', checked_trial)
    row = checked(data, shift, trainee)

    assert row['status'] == 'blocked' and not row['fills']
    if pairing_only:
        assert row['supervision']['choices'] == [] and row['supervision']['proposal'] is None
    else:
        assert any(f['code'] == finding['code'] for f in row['findings'])


@pytest.mark.parametrize('case', ['none', 'partial', 'break', 'absent', 'wrong-capability', 'expired-grant',
                                 'wrong-service-grant', 'capacity-full', 'dated-cap', 'rank-limit', 'commitment', 'lead-only'])
def test_no_qualified_whole_attendance_spare_place_remains_blocked(h, case):
    _, data, shift, trainee, supervisor, other = world(h)
    if case == 'none':
        shift['participants'] = []
    if case == 'partial':
        shift['participants'][0]['end'] = '2026-10-04T10:00:00+02:00'
    if case == 'break':
        shift['participants'][0]['segments'] = [{'start': START, 'end': '2026-10-04T09:00:00+02:00'},
            {'start': '2026-10-04T10:00:00+02:00', 'end': END}]
    if case == 'absent':
        data['availability'].append({'id': 'supervisor-absence', 'person_id': supervisor, 'start': '2026-10-04T09:00:00+02:00',
            'end': '2026-10-04T10:00:00+02:00', 'kind': 'actual_absence'})
    grants = [g for g in data['grants'] if g['person_id'] == supervisor and g['capability_id'] == h.seed['supervisor_capability']]
    if case in {'wrong-capability', 'lead-only'}:
        for grant in grants:
            data['grants'].remove(grant)
        shift['participants'][0]['team_lead'] = True
    if case == 'expired-grant':
        for grant in grants:
            grant['ends_on'] = '2026-10-04'
    if case == 'wrong-service-grant':
        for grant in grants:
            grant['service_id'] = h.seed['services'][1]
    if case == 'capacity-full':
        shift['type_snapshot']['definition']['supervision']['trainees_per_supervisor'] = 1
        shift['participants'].append({'person_id': other, 'start': START, 'end': END, 'participation': 'trainee',
            'supervisor_person_id': supervisor, 'id': 'kept-trainee', 'shift_id': shift['id'], 'overtime': False})
    if case in {'dated-cap', 'rank-limit'}:
        rule = ({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 0} if case == 'dated-cap' else
                {'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [h.configure('categories', {'name': 'Other qualification', 'starts_on': '2020-01-01'})['record']['id']]})
        policy = h.policy(rule, {'person_id': supervisor, 'start_time': '09:00', 'end_time': '10:00'})
        data['policies'] = [policy]
    if case == 'commitment':
        other_shift = copy.deepcopy(shift)
        other_shift['id'] = 'other-hidden-duty'
        data['shifts'].append(other_shift)  # Outside focus still occupies the supervisor.
    row = checked(data, shift, trainee)
    assert row['status'] == 'blocked' and not row['fills']
    assert not row['supervision']['choices'] and row['supervision']['proposal'] is None
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in row['findings']}


def test_multiple_supervisors_require_explicit_choice_and_reject_wrong_selection(h):
    w, data, shift, trainee, supervisor, other = world(h)
    shift['participants'].append({**shift['participants'][0], 'person_id': other, 'id': 'second'})
    row = checked(data, shift, trainee)
    assert {c['supervisor_person_id'] for c in row['supervision']['choices']} == {supervisor, other}
    assert row['status'] == 'warn' and not row['fills'] and row['supervision']['choice_required']
    assert row['supervision']['proposal'] is None
    for pid in (supervisor, other):
        selected = checked(data, shift, trainee, supervisor_person_id=pid)
        assert selected['status'] == 'ok' and selected['fills']
        assert selected['supervision']['proposal']['supervisor_person_id'] == pid
        assert evaluate(trial(data, shift, selected['supervision']['proposal']))['valid']
    invalid = checked(data, shift, trainee, supervisor_person_id=trainee)
    assert invalid['status'] == 'blocked' and invalid['supervision']['proposal'] is None
    assert 'SUPERVISOR_SELECTION_INVALID' in {f['code'] for f in invalid['findings']}
    # Request schema/API selection also reaches the identical trial.
    result = options(h, w, shift['id'], supervisor_person_id=supervisor)
    assert next(r for r in result['candidates'] if r['person_id'] == trainee)['supervision']['proposal']['supervisor_person_id'] == supervisor


def test_shared_supervisor_spare_capacity_does_not_rewrite_existing_pair(h):
    _, data, shift, trainee, supervisor, other = world(h)
    shift['participants'].append({'person_id': other, 'start': START, 'end': END, 'participation': 'trainee',
        'supervisor_person_id': supervisor, 'id': 'kept-trainee', 'shift_id': shift['id'], 'fixed': True, 'overtime': False})
    row = checked(data, shift, trainee)
    assert row['status'] == 'ok' and row['fills']
    assert row['supervision']['proposal']['supervisor_person_id'] == supervisor
    assert evaluate(trial(data, shift, row['supervision']['proposal']))['valid']


def test_independent_blocker_stays_factual_with_named_plan(h):
    _, data, shift, trainee, supervisor, _ = world(h)
    data['availability'].append({'id': 'trainee-absence', 'person_id': trainee, 'start': START, 'end': END, 'kind': 'actual_absence'})
    row = checked(data, shift, trainee)
    assert row['supervision']['proposal']['supervisor_person_id'] == supervisor
    assert row['status'] == 'blocked' and not row['fills']
    assert 'UNAVAILABLE' in {f['code'] for f in row['findings']}
    assert 'SUPERVISION_PAIRING' not in {f['code'] for f in row['findings']}


def test_required_attachment_limits_choices_and_retain_why_preserves_actual_pair(h):
    w, data, shift, trainee, supervisor, other = world(h)
    shift['participants'].append({**shift['participants'][0], 'person_id': other, 'id': 'second'})
    data['mentorships'].append({'person_id': trainee, 'mentor_id': supervisor, 'strength': 'required',
        'starts_on': '2020-01-01', 'ends_on': None})
    assert checked(data, shift, trainee)['supervision']['proposal']['supervisor_person_id'] == supervisor
    original = dict(shift['participants'][0], person_id=other, supervisor_person_id=supervisor, participation='trainee', fixed=True)
    shift['participants'] = [shift['participants'][0], original]
    [row], _ = staffing.check_people(data, shift, original, {trainee}, retain_assignment=True)
    assert row['supervision']['proposal']['supervisor_person_id'] == supervisor
    assert row['supervision']['choices'] == []
    actual = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[{
        'person_id': trainee, 'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00',
        'supervisor_person_id': supervisor}, supervisor], typ=shift['assignment_type_id'])
    result = why(h, actual['workspace'], [actual['shift_id']], person_id=trainee)
    assert result['sessions'][0]['rows'][0]['supervisor_person_id'] == supervisor


def test_replacement_and_best_plan_keep_association_hidden_roster_and_attendance(h):
    _, data, shift, trainee, supervisor, other = world(h)
    shift['participants'].append({**shift['participants'][0], 'person_id': other, 'id': 'replace',
        'participation': 'trainee', 'supervisor_person_id': supervisor, 'fixed': True})
    original = copy.deepcopy(data)
    [row], slot = staffing.check_people(data, shift, shift['participants'][1], {trainee})
    assert row['supervision']['proposal']['supervisor_person_id'] == supervisor
    assert aware(row['supervision']['proposal']['start']) == aware(slot['start'])
    plan = issues.best_replacements(data, {(shift['id'], other): ['test']}, {trainee})
    assert plan[0]['replacement_id'] == trainee and plan[0]['supervisor_person_id'] == supervisor
    assert data == original


def test_dated_grant_change_rejects_preview_and_old_client_never_bypasses_check(h):
    # D65 (docs/user-guide.md:49-55): a new or worsened blocker refuses the edit, even with a reason.
    w, data, shift, trainee, supervisor, _ = world(h)
    original_shifts = h.detail(w)['shifts']
    proposal = checked(data, shift, trainee)['supervision']['proposal']
    command = command_for(w, shift, proposal)
    preview = h.client('coordinator').post('/api/planner/preview', json=command)
    assert preview.status_code == 200 and preview.json()['validation']['valid']
    with transaction(h.app.state.engine, write=True) as db:
        grant = db.scalar(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == supervisor,
            m.CapabilityGrant.capability_id == h.seed['supervisor_capability']))
        grant.revoked = True
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    original = h.detail(w)
    assert original['shifts'] == original_shifts
    stale = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())},
        json={**command, 'expected_fingerprint': preview.json()['source_fingerprint']})
    assert stale.status_code == 409 and stale.json()['error']['code'] == 'STALE_PREVIEW'
    fresh = h.client('coordinator').post('/api/planner/preview', json=command)
    assert fresh.status_code == 422 and fresh.json()['error']['code'] == 'EDIT_INVALID'
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in fresh.json()['error']['details']['findings']}
    saved = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json=command)
    assert saved.status_code == 422 and saved.json()['error']['code'] == 'EDIT_INVALID'
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in saved.json()['error']['details']['findings']}
    legacy = command_for(w, shift, {**proposal, 'supervisor_person_id': None})
    checked_legacy = h.client('coordinator').post('/api/planner/preview', json=legacy)
    assert checked_legacy.status_code == 422 and checked_legacy.json()['error']['code'] == 'EDIT_INVALID'
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in checked_legacy.json()['error']['details']['findings']}
    assert h.detail(w)['shifts'] == original['shifts']
    assert h.detail(w)['workspace'] == original['workspace']


@pytest.mark.parametrize('role', s.ROLE_NAMES)
def test_permission_and_privacy_use_canonical_roles(h, role):
    w, _, shift, trainee, _, _ = world(h)
    if role not in h.seed['identities']:
        identity(h, role, [role])
    h.command('coordinator', 'availability.record', {'person_id': trainee, 'kind': 'actual_absence',
        'start': START, 'end': END, 'private_reason': 'SECRET_PRIVATE_ABSENCE'})
    body = {'workspace_id': w['id'], 'shift_id': shift['id'], 'expected_revision': w['revision']}
    reply = h.client(role).post('/api/planner/fill-options', json=body)
    assert reply.status_code == (200 if role in {'admin', 'coordinator'} else 403)
    assert 'SECRET_PRIVATE_ABSENCE' not in reply.text


def test_no_per_candidate_sql_and_why_score_trials_use_same_proposal(h, monkeypatch):
    w, data, shift, trainee, supervisor, _ = world(h)
    calls = []
    def sql(*args):
        calls.append(1)
    event.listen(h.app.state.engine, 'before_cursor_execute', sql)
    try:
        h.client('coordinator')
        calls.clear()
        options(h, w, shift['id'])
        first = len(calls)
        # Candidate evaluation is pure: one snapshot, no SQL inside any validator trial.
        real = staffing.evaluate
        def checked_evaluate(*args, **kwargs):
            count = len(calls)
            result = real(*args, **kwargs)
            assert len(calls) == count
            return result
        monkeypatch.setattr(staffing, 'evaluate', checked_evaluate)
        calls.clear()
        options(h, w, shift['id'])
        assert len(calls) == first
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', sql)
    result = why(h, w, [shift['id']], person_id=trainee)
    row = result['sessions'][0]['rows'][0]
    assert row['supervision']['proposal']['supervisor_person_id'] == supervisor
    from packages.domain.score import schedule_score, score_effect
    exact = trial(data, shift, row['supervision']['proposal'])
    expected = score_effect(schedule_score(exact, evaluate(exact), {}, limit=0), schedule_score(data, evaluate(data), {}, limit=0))
    assert {k: row['effect'][k] for k in expected} == expected


def test_legacy_suggestions_trial_the_exact_explicit_trainee_slot(h):
    w, data, shift, _, supervisor, other = world(h)
    # This person is not in the trainee rank: explicit participation still needs a named plan.
    response = h.client('coordinator').post('/api/planner/staffing-suggestions', json={
        'workspace_id': w['id'], 'shift_id': shift['id'], 'expected_revision': w['revision'],
        'slot': {'start': START, 'end': END, 'participation': 'trainee', 'overtime': True, 'fixed': True}})
    assert response.status_code == 200, response.text
    row = next(r for r in response.json()['candidates'] if r['person_id'] == other)
    assert row['whole_candidate_valid']
    proposal = row['supervision']['proposal']
    assert proposal['supervisor_person_id'] == supervisor
    assert proposal['overtime'] and proposal['fixed'] and proposal['participation'] == 'trainee'
    assert evaluate(trial(data, shift, proposal))['valid']


def test_dated_qualification_must_last_through_midnight_and_attendance_breaks(h):
    _, data, shift, trainee, supervisor, _ = world(h)
    shift['start'], shift['end'] = '2026-10-04T22:00:00+02:00', '2026-10-05T02:00:00+02:00'
    shift['participants'][0].update(start=shift['start'], end=shift['end'])
    for grant in data['grants']:
        if grant['person_id'] == supervisor and grant['capability_id'] == h.seed['supervisor_capability']:
            grant['ends_on'] = '2026-10-05'
    row = checked(data, shift, trainee)
    assert row['status'] == 'blocked' and row['supervision']['proposal'] is None


def test_existing_whole_duty_lead_requirement_is_not_satisfied_by_pairing(h):
    _, data, shift, trainee, supervisor, _ = world(h)
    # A current governed-rule snapshot; no legacy type setting or rule write is needed.
    data['policies'].append({'id': str(uuid.uuid4()), 'revision': 1, 'name': 'Whole shift named lead',
        'status': 'active', 'active': True, 'department_id': data['workspace']['department_id'],
        'starts_on': '2020-01-01', 'ends_on': None, 'definition': s.PolicyDefinition.model_validate({
            'severity': 'mandatory', 'rule': {'kind': 'team_lead_requirement', 'minimum': 1,
            'continuity': 'whole_duty'}, 'scope': {}}).model_dump(mode='json')})
    row = checked(data, shift, trainee)
    proposal = row['supervision']['proposal']
    assert proposal and proposal['supervisor_person_id'] == supervisor and not proposal['team_lead']
    exact = evaluate(trial(data, shift, proposal))
    assert 'LEAD_GAP' in {f['code'] for f in exact['findings']}
    assert row['status'] == 'warn' and not row['fills']
    assert 'SESSION_FINDINGS_REMAIN' in {f['code'] for f in row['findings']}


def test_bulk_replacement_records_the_previewed_named_pair_and_keeps_other_rows(h):
    w, _, shift, trainee, supervisor, other = world(h)
    h.command('coordinator', 'membership.create', {'person_id': other,
        'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    filled = h.command('coordinator', 'shift.update', command_for(w, shift, {
        'person_id': other, 'start': START, 'end': END, 'supervisor_person_id': supervisor})['payload'], revision=w['revision'])
    w = filled['workspace']
    h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'actual_absence', 'start': START, 'end': END,
        'private_reason': 'Fictional absence for replacement validation'})
    w = h.lifecycle(w, 'validate')['workspace']
    from .test_resolve_issues import preview, resolve, issues as findings
    keys = [issues.issue_key(f) for f in findings(h, w, 'UNAVAILABLE')]
    assert keys
    before = h.detail(w)['shifts'][0]['participants']
    offered = preview(h, w, keys)
    assert offered['plan'][0]['replacement_id'] == trainee
    assert offered['plan'][0]['supervisor_person_id'] == supervisor
    done = resolve(h, w, 'replace', keys, offered['plan_hash'])
    assert done['validation']['valid']
    after = h.detail(done['workspace'])['shifts'][0]['participants']
    assert next(p for p in after if p['person_id'] == trainee)['supervisor_person_id'] == supervisor
    assert next(p for p in after if p['person_id'] == supervisor) == next(p for p in before if p['person_id'] == supervisor)


def test_supervision_trial_work_counts(h, monkeypatch):
    """One full baseline plus one full placement per candidate, independent of supervisor count."""
    import json
    import os
    from pathlib import Path
    from collections import Counter
    _, data, shift, trainee, supervisor, other = world(h)
    second = str(uuid.uuid4())
    data['people'][second] = {**data['people'][trainee], 'id': second, 'display_name': 'Second trainee'}
    for name in ('memberships', 'eligibilities', 'grants'):
        data[name] += [{**r, 'id': str(uuid.uuid4()), 'person_id': second}
                       for r in list(data[name]) if r['person_id'] == trainee]
    shift['participants'].append({**shift['participants'][0], 'id': 'second-supervisor', 'person_id': other})
    counts = Counter()
    real = staffing.evaluate
    def counted(source, **kwargs):
        if kwargs.get('quota_only'):
            counts['quota_only'] += 1
        counts['partial' if source.get('_partial') else 'full'] += 1
        counts['full_session_work' if not source.get('_partial') else 'partial_session_work'] += len(
            source['focus_ids'] if not source.get('_partial') else source['_partial']['shifts'])
        return real(source, **kwargs)
    monkeypatch.setattr(staffing, 'evaluate', counted)
    candidates = {trainee, second}
    index = staffing.people_index(data)
    rows, _ = staffing.check_people(data, shift, None, candidates, index=index)
    assert len(index['supervision_pool']) == 1
    assert all(r['supervision']['choice_required'] and len(r['supervision']['choices']) == 2 for r in rows)
    if path := os.getenv('ROTA_MANUAL_WORK_REPORT'):
        Path(path).write_text(json.dumps({'candidates': len(candidates), 'supervisors': 2, 'canonical_checks': dict(counts)}, indent=2)+'\n')
    assert counts['full'] <= 1 + len(candidates)
    assert counts['quota_only'] == 0
    assert counts['partial'] > 0


def test_streaming_checks_unblocked_people_before_supervision_plans_and_keeps_rows(h, monkeypatch):
    """Issue 1381: a page checks a likely choice first; every row and the name order stay the full scan's."""
    _, data, shift, trainee, supervisor, other = world(h)
    absent = str(uuid.uuid4())  # sorts first by name, and is away: a factual blocker with a visible plan
    data['people'][absent] = {**data['people'][trainee], 'id': absent, 'display_name': 'AAA synthetic trainee'}
    for name in ('memberships', 'eligibilities', 'grants'):
        data[name] += [{**r, 'id': str(uuid.uuid4()), 'person_id': absent}
                       for r in list(data[name]) if r['person_id'] == trainee]
    data['availability'].append({'id': 'absent-trainee', 'person_id': absent, 'start': START, 'end': END,
                                 'kind': 'actual_absence'})
    original = copy.deepcopy(data)
    full, _ = staffing.check_people(data, shift, None, {absent, trainee, other}, include_reason_short=True)
    assert data == original
    checked_order, pages = [], []
    plan = staffing.supervision_plan

    def recorded(index, target, kept, candidate, info, **kwargs):
        checked_order.append(candidate['person_id'])
        return plan(index, target, kept, candidate, info, **kwargs)

    monkeypatch.setattr(staffing, 'supervision_plan', recorded)
    streamed, _ = staffing.check_people(data, shift, None, {absent, trainee, other}, include_reason_short=True,
                                        progress=lambda rows, total: pages.append([r['person_id'] for r in rows]))
    assert data == original
    assert streamed == full and [r['person_id'] for r in streamed][0] == absent
    # The unblocked non-trainee is the first choice; the absent trainee's plan is checked last.
    assert pages[0] == [other] and checked_order == [other, trainee, absent]
    rows = {r['person_id']: r for r in streamed}
    assert rows[other]['status'] != 'blocked' and 'supervision' not in rows[other]
    assert rows[absent]['status'] == 'blocked' and rows[absent]['supervision']['proposal']['supervisor_person_id'] == supervisor
    assert rows[trainee]['supervision']['proposal']['supervisor_person_id'] == supervisor


def test_supervision_choices_reuse_the_prepared_commitment_index(h, monkeypatch):
    """The supervisor pool updates only this session in the prepared commitments, never rescans the rota."""
    from packages.domain import validation
    _, data, shift, trainee, supervisor, other = world(h)
    shift['participants'].append({**shift['participants'][0], 'id': 'second-supervisor', 'person_id': other})
    kept = list(shift['participants'])
    context = {**data, 'shifts': [dict(r, participants=kept) if r['id'] == shift['id'] else r for r in data['shifts']]}
    rescan = validation.supervision_commitments
    expected = {pid: sorted(rows) for pid, rows in rescan(context).items()}
    index = staffing.people_index(data)
    pool_scans = []

    def scanned(view):
        if sys._getframe(1).f_code is staffing.supervision_plan.__code__:
            pool_scans.append(view)
        return rescan(view)

    monkeypatch.setattr(validation, 'supervision_commitments', scanned)
    [row], _ = staffing.check_people(data, shift, None, {trainee}, index=index)
    assert {c['supervisor_person_id'] for c in row['supervision']['choices']} == {supervisor, other}
    assert list(index['supervision_pool'].values()) == [{supervisor, other}]
    assert pool_scans == []
    reused = staffing._trial_supervision_commitments(index['fast'], shift, kept)
    assert {pid: sorted(rows) for pid, rows in reused.items() if rows} == expected


def clone_person(data, source, name, *, without_capability=None):
    """A synthetic copy of `source`'s facts, less any grant of `without_capability`."""
    pid = str(uuid.uuid4())
    data['people'][pid] = {**data['people'][source], 'id': pid, 'display_name': name}
    for key in ('memberships', 'eligibilities', 'grants'):
        data[key] += [{**row, 'id': str(uuid.uuid4()), 'person_id': pid} for row in list(data[key])
                      if row['person_id'] == source and not (key == 'grants' and row['capability_id'] == without_capability)]
    data['_person_rows'] = index_person_rows(data)
    return pid


def add_session(data, template, start, end, seats):
    """A copy of `template` at start-end. `seats`: person ids, or (person id, named supervisor, team lead)."""
    row = copy.deepcopy(template)
    row['id'] = str(uuid.uuid4())
    seat = template['participants'][0]
    row.update(start=start, end=end, participants=[])
    for entry in seats:
        pid, named, lead = entry if isinstance(entry, tuple) else (entry, None, False)
        row['participants'].append({**seat, 'id': str(uuid.uuid4()), 'shift_id': row['id'], 'person_id': pid,
                                    'start': start, 'end': end, 'supervisor_person_id': named, 'team_lead': lead})
    data['shifts'].append(row)
    data['focus_ids'].append(row['id'])
    return row


def assert_streamed_matches_full(monkeypatch, data, shift, candidates, *, first, second):
    """The full scan checks `first` before `second` and streaming checks `second` first; check_people and
    fill_options return the same rows and verdicts either way, and neither changes the caller's snapshot."""
    from tests.test_fill_options_async import run_fill_options
    original = copy.deepcopy(data)
    plan, order = staffing.supervision_plan, []

    def recorded(index, target, kept, candidate, info, **kwargs):
        order.append(candidate['person_id'])
        return plan(index, target, kept, candidate, info, **kwargs)

    monkeypatch.setattr(staffing, 'supervision_plan', recorded)
    full, _ = staffing.check_people(data, shift, None, candidates, include_reason_short=True)
    assert order.index(first) < order.index(second)
    order.clear()
    streamed, _ = staffing.check_people(data, shift, None, candidates, include_reason_short=True,
                                        progress=lambda rows, total: None)
    assert order.index(second) < order.index(first)
    assert streamed == full and data == original
    options = run_fill_options(monkeypatch, data, shift, None)
    pages = []
    assert run_fill_options(monkeypatch, data, shift, None, progress=pages.append) == {**options, 'evaluated_at': ANY}
    assert pages and data == original
    rows = {row['person_id']: row for row in full}
    assert {pid: (row['status'], row['fills'], row['findings']) for pid, row in rows.items()} == {
        pid: (row['status'], row['fills'], row['findings']) for pid, row in
        ((row['person_id'], row) for row in options['candidates']) if pid in candidates}
    return rows


def codes(row):
    return [(f['code'], f['severity']) for f in row['findings']]


def test_weekly_supervision_spread_on_another_duty_is_existing_in_any_check_order(h, monkeypatch):
    """Issue 1381 review: a week's mandatory supervisor imbalance over a candidate's other duty is not theirs."""
    h.policy({'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'calendar_week', 'mode': 'levelled',
              'maximum_gap': 1})
    w, *_ = world(h)
    data = h.snapshot(w)
    first, trainee, supervisor, other = data['shifts'][0], *h.seed['people']
    capability = h.seed['supervisor_capability']
    second = clone_person(data, supervisor, 'Second synthetic supervisor')
    paired = [clone_person(data, trainee, f'Paired synthetic trainee {n}') for n in (1, 2)]
    ordinary = clone_person(data, other, 'ZZZ synthetic candidate', without_capability=capability)
    data['people'][trainee]['display_name'] = 'AAA synthetic trainee'
    data['shifts'].remove(first)
    data['focus_ids'].remove(first['id'])
    monday = add_session(data, first, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                         [supervisor, second, (paired[0], supervisor, False), ordinary])
    target = add_session(data, first, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00',
                         [supervisor, second, (paired[1], supervisor, False)])
    week = [f for f in evaluate(data)['findings'] if f['code'] == 'SUPERVISION_LEVEL']
    assert week and {*week[0]['detail']['affected_shift_ids']} == {monday['id'], target['id']}
    rows = assert_streamed_matches_full(monkeypatch, data, target, {trainee, ordinary}, first=trainee, second=ordinary)
    # The extra seat's own surplus-cover warning is new; the week's existing imbalance is not.
    assert rows[ordinary]['status'] == 'warn' and codes(rows[ordinary]) == [('SURPLUS_COVER', 'warning')]
    # Mandatory spread still binds: pairing with the busier supervisor would widen the gap, so it is not offered.
    assert [c['supervisor_person_id'] for c in rows[trainee]['supervision']['choices']] == [second]


def test_pooled_cover_gap_is_compared_on_the_same_anchor_in_any_check_order(h, monkeypatch):
    """Issue 1381 review: a mandatory service-group gap that the candidate narrows never blocks them."""
    h.policy({'kind': 'minimum_cover', 'minimum': 5, 'aggregation': 'service_group'},
             {'service_ids': [h.seed['services'][0]]})
    w, _, _, trainee, supervisor, other = world(h)
    data = h.snapshot(w)
    first = data['shifts'][0]
    second = clone_person(data, supervisor, 'Second synthetic supervisor')
    ordinary = clone_person(data, other, 'ZZZ synthetic candidate', without_capability=h.seed['supervisor_capability'])
    data['people'][trainee]['display_name'] = 'AAA synthetic trainee'
    target = add_session(data, first, START, END, [second])
    gaps = [f for f in evaluate(data)['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f['severity'] == 'error']
    assert gaps and all(f['rule_id'] for f in gaps)
    rows = assert_streamed_matches_full(monkeypatch, data, target, {trainee, ordinary}, first=trainee, second=ordinary)
    assert (rows[ordinary]['status'], rows[ordinary]['findings']) == ('ok', [])


def apart_world(h):
    """Morning and afternoon on one day: the morning colleague must work apart from the afternoon supervisor."""
    trainee, supervisor, other = h.seed['people']
    h.policy({'kind': 'together_apart', 'person_ids': [other, supervisor], 'mode': 'apart', 'level': 'day'},
             severity='advisory')
    w, *_ = world(h)
    data = h.snapshot(w)
    morning = data['shifts'][0]
    ordinary = clone_person(data, other, 'ZZZ synthetic candidate', without_capability=h.seed['supervisor_capability'])
    morning['participants'] = [{**morning['participants'][0], 'person_id': pid, 'id': str(uuid.uuid4())}
                               for pid in (other, ordinary)]
    target = add_session(data, morning, '2026-10-04T13:00:00+02:00', '2026-10-04T17:00:00+02:00', [supervisor])
    apart = [f for f in evaluate(data)['findings'] if f['code'] == 'WORK_APART']
    assert apart and all(f['severity'] == 'warning' for f in apart)
    return data, target, trainee, ordinary


def test_existing_work_apart_across_a_candidate_duty_is_not_theirs_in_any_check_order(h, monkeypatch):
    """Issue 1381 review: an advisory apart finding between two colleagues is not the unrelated candidate's."""
    data, target, trainee, ordinary = apart_world(h)
    data['people'][trainee]['display_name'] = 'AAA synthetic trainee'
    rows = assert_streamed_matches_full(monkeypatch, data, target, {trainee, ordinary}, first=trainee, second=ordinary)
    assert (rows[ordinary]['status'], rows[ordinary]['findings']) == ('ok', [])


def test_early_blocker_cleared_on_a_supervised_duty_checks_the_same_in_any_order(h, monkeypatch):
    """A candidate whose absence is kept for the final trial is checked after trainees while streaming; same row."""
    data, target, trainee, ordinary = apart_world(h)
    data['people'][ordinary]['display_name'] = 'AAA synthetic candidate'
    data['people'][trainee]['display_name'] = 'ZZZ synthetic trainee'
    data['availability'].append({'id': 'absent-candidate', 'person_id': ordinary, 'start': target['start'],
                                 'end': target['end'], 'kind': 'actual_absence'})
    rows = assert_streamed_matches_full(monkeypatch, data, target, {trainee, ordinary}, first=ordinary, second=trainee)
    assert rows[ordinary]['status'] == 'blocked' and 'WORK_APART' not in {c for c, _ in codes(rows[ordinary])}
    assert rows[ordinary]['findings'][0]['code'] == 'UNAVAILABLE'


def propose(h, catalogue_id, lines):
    current = next((e['rule'] for e in h.get('coordinator', '/api/rules/catalogue')['entries']
                    if e['id'] == catalogue_id), None)
    record = h.command('coordinator', 'rule.propose', {
        'catalogue_id': catalogue_id, 'reason': 'Synthetic rule', 'lines': [
            *(current['definition']['rule']['lines'] if current else []),
            *({'id': str(uuid.uuid4()), **line} for line in lines)],
        'expected_policy_id': current['id'] if current else None,
        'expected_revision': current['revision'] if current else None})['record']
    return h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'},
                     record['id'], record['revision'])['record']


def test_existing_lead_turn_preference_is_compared_with_the_same_lead_checks(h, monkeypatch):
    """Lead-turn preferences are checked on both sides of the candidate comparison, so an existing one stays."""
    trainee, supervisor, other = h.seed['people']
    leads = {'conditions': [{'field': 'person_ids', 'values': [supervisor, other]}]}
    w, data, first, *_ = world(h)
    duty = {'conditions': [{'field': 'assignment_type_ids', 'values': [first['assignment_type_id']]}]}
    propose(h, 'team_leads', [{'where': duty, 'who': leads, 'numbers': {
        'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}}}])
    # The goal names no one, so each candidate's own reduced check reads it too.
    propose(h, 'fair_share', [{'where': duty, 'who': None, 'numbers': {'apply': {'value': None, 'level': 'medium'}},
                               'settings': {'balance_goal': {'metric': 'lead_turns', 'period': 'rota',
                                                             'aim': 'least_used_lead'}}}])
    data = h.snapshot(w)
    first = data['shifts'][0]
    ordinary = clone_person(data, other, 'ZZZ synthetic candidate', without_capability=h.seed['supervisor_capability'])
    data['people'][trainee]['display_name'] = 'AAA synthetic trainee'
    # The candidate's own earlier duty is the supervisor's earlier lead turn, so their reduced check counts it.
    first['participants'] = [{**first['participants'][0], 'person_id': pid, 'team_lead': pid == supervisor,
                              'id': str(uuid.uuid4())} for pid in (supervisor, other, ordinary)]
    target = add_session(data, first, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                         [(supervisor, None, True), other])
    assert any(f['code'] == 'LEAD_TURNS_PREFERENCE' and f['shift_id'] == target['id']
               for f in evaluate(data)['findings'])
    rows = assert_streamed_matches_full(monkeypatch, data, target, {trainee, ordinary}, first=trainee, second=ordinary)
    assert rows[ordinary]['status'] == 'warn' and codes(rows[ordinary]) == [('SURPLUS_COVER', 'warning')]
