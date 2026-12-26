"""A handover needs a real, uninterrupted meeting between two qualified people."""
from copy import deepcopy
from datetime import timedelta

import pytest

from packages.domain.conditions import active_rules
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import feasible, solve
from tests.test_conversion_safety_kinds import store_level
from tests.test_organisation_isolation import runtime, tenants  # noqa: F401
from tests.test_rule_catalogue_api import approve, line, propose


KIND = 'handover_overlap'


def handover(h, *, cover_from=0, departure='08:00', arrival='11:30', days_before=0, **fields):
    h.seed['locations'][0] = h.configure('locations', {'name': 'Transfer room', 'starts_on': '2020-01-01',
        'location_type_id': h.seed['location_type'], 'capacity': 4})['record']['id']
    incoming = h.configure('assignment_types', {'name': 'Incoming', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1, 'from_minute': cover_from}]}})['record']['id']
    return line(numbers={'min': {'value': 15, 'level': 'mandatory'}},
                settings={KIND: {'service_id': h.seed['services'][0], 'from_type_id': h.seed['type'],
                                 'from_start': departure, 'from_days_before': days_before,
                                 'to_type_id': incoming, 'to_start': arrival}},
                where={'conditions': [{'field': 'location_ids', 'values': [h.seed['locations'][0]]}]},
                **fields)


def activate(h, row):
    return approve(h, propose(h, KIND, [row], catalogue_version=2)['record'])


def gaps(data):
    return [f for f in finding_observations(evaluate(data)) if f['code'] == 'HANDOVER_OVERLAP']


@pytest.mark.parametrize('minutes', [-1, 0, 14, 15])
def test_midnight_threshold_and_signoff(h, minutes):
    row = handover(h, departure='19:00', arrival='23:55', who={'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]})
    record = activate(h, row)
    start = aware('2026-10-04T23:55:00+02:00')
    w = h.shift(h.workspace(), '2026-10-04T19:00:00+02:00', (start + timedelta(minutes=minutes)).isoformat())['workspace']
    w = h.shift(w, start.isoformat(), '2026-10-05T05:00:00+02:00', people=[h.seed['people'][1]],
                typ=row['settings'][KIND]['to_type_id'])['workspace']
    data = h.snapshot(w)
    before = deepcopy(data)
    if minutes < 15:
        [gap] = gaps(data)
        assert gap['severity'] == 'error' and gap['rule_id'] == record['id']
        assert gap['detail']['minimum_minutes'] == 15
        result = solve(data, 11)
        assert result['solver_status'] == 'INFEASIBLE'
        if minutes == 0:
            assert any(r.get('rule_id') == record['id'] and set(r['session_ids']) == set(data['focus_ids'])
                       for proof in result['diagnostics'] for r in proof.get('requirements', ()))
        for sid in data['focus_ids']:
            scoped = {**data, 'generation_session_ids': [sid]}
            assert [f['shift_id'] for f in gaps(scoped)] == [sid]
            assert solve(scoped, 11, diagnostic_proposal=True)['solver_status'] == 'INFEASIBLE'
        refusal = h.lifecycle(w, 'submit', status=422)['error']
        assert refusal['code'] == 'VALIDATION_FAILED'
        assert any(f['code'] == gap['code'] for f in refusal['details']['findings'])
    else:
        assert not gaps(data)
        feasible(data, solve(data, 11))
        for sid in data['focus_ids']:
            scoped = {**data, 'generation_session_ids': [sid]}
            feasible(scoped, solve(scoped, 11))
        h.lifecycle(w, 'submit')
    assert data == before


def test_only_mandatory_valid_scoped_pairs_can_be_approved(h):
    row = handover(h)
    alone = {**row, 'who': {'conditions': [{'field': 'person_ids', 'values': [h.seed['people'][0]]}]}}
    preview = h.client('coordinator').post(f'/api/rules/catalogue/{KIND}/check',
                                           json={'catalogue_version': 2, 'lines': [alone]}).json()
    [warning] = [w for w in preview['warnings'] if w['kind'] == 'pool_shortfall']
    assert (warning['required'], warning['eligible_people']) == (2, 1)
    [issue] = preview['issues']
    assert issue['field'].endswith('lines.0.who') and 'two different people' in issue['message']
    for value, level in [(0, 'mandatory'), (1.5, 'mandatory'), (15, 'medium')]:
        invalid = {**row, 'numbers': {'min': {'value': value, 'level': level}}}
        propose(h, KIND, [invalid], status=422, catalogue_version=2)
    propose(h, KIND, [{**row, 'settings': {}}], status=422, catalogue_version=2)
    for changes in ({'from_start': '24:00'}, {'to_start': '08:00'}, {'from_days_before': -1}):
        settings = {KIND: {**row['settings'][KIND], **changes}}
        propose(h, KIND, [{**row, 'settings': settings}], status=422, catalogue_version=2)
    record = activate(h, row)
    store_level(h, record, 0, 'min')
    data = h.snapshot(h.workspace())
    [effective] = [p['definition'] for p in active_rules(data) if p['id'] == record['id']]
    assert effective['severity'] == 'mandatory'
    assert effective['rule'] == {'kind': KIND, 'minutes': 15, **row['settings'][KIND]}


def test_foreign_duty_types_cannot_be_used_on_either_side(tenants):
    h, _, other, _ = tenants
    row = handover(h)
    for field in ('from_type_id', 'to_type_id', 'service_id'):
        foreign = {KIND: {**row['settings'][KIND], field: other['service'] if field == 'service_id' else other['type']}}
        propose(h, KIND, [{**row, 'settings': foreign}], status=404, catalogue_version=2)


def test_scheduled_presence_and_qualification_on_both_sides(h):
    first, second, other = h.seed['people'][:3]
    # Ordinary cover starts after the break so the handover is the only possible shortfall.
    row = handover(h, cover_from=16, who={'conditions': [{'field': 'person_ids', 'values': [first, second]}]})
    activate(h, row)
    w = h.shift(h.workspace(), people=[first])['workspace']
    w = h.shift(w, '2026-10-04T11:30:00+02:00', '2026-10-04T15:00:00+02:00', people=[second],
                typ=row['settings'][KIND]['to_type_id'])['workspace']
    data = h.snapshot(w)
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0}
    outgoing, incoming = sorted(data['shifts'], key=lambda s: aware(s['start']))
    left, right = outgoing['participants'][0], incoming['participants'][0]
    left['fixed'] = right['fixed'] = True
    assert not gaps(data)
    for participant in (left, right):
        original = participant['person_id']
        participant['person_id'] = other
        assert gaps(data)
        participant['person_id'] = original
    right['person_id'] = first
    assert gaps(data)
    assert gaps(data)[0]['detail']['observed_minutes'] == 0
    right['person_id'] = second
    # Two fragments totalling 28 minutes still cannot make one fifteen-minute meeting.
    right['segments'] = [{'start': right['start'], 'end': '2026-10-04T11:44:00+02:00'},
                         {'start': '2026-10-04T11:46:00+02:00', 'end': right['end']}]
    assert [f['code'] for f in finding_observations(evaluate(data)) if f['severity'] == 'error'] == ['HANDOVER_OVERLAP']
    assert gaps(data)[0]['detail']['observed_minutes'] == 14
    assert solve(data, 11, feasibility_only=True)['solver_status'] == 'INFEASIBLE'
    right['segments'][1]['start'] = '2026-10-04T11:45:00+02:00'
    assert not gaps(data)
    feasible(data, solve(data, 11))
    right['segments'] = []
    right['person_id'] = other
    assert solve(data, 11, feasibility_only=True)['solver_status'] == 'INFEASIBLE'
    incoming['participants'] = []
    draft = feasible(data, solve(data, 11))
    assert [p['person_id'] for s in draft['shifts'] if s['id'] == incoming['id']
            for p in s['participants']] == [second]

    incoming['participants'] = [right]
    incoming['location_id'] = h.seed['locations'][1]
    assert not gaps(data)
    feasible(data, solve(data, 11))
    outgoing['location_id'] = incoming['location_id']
    assert not gaps(data)
    incoming['location_id'] = outgoing['location_id'] = h.seed['locations'][0]
    outgoing['assignment_type_id'], incoming['assignment_type_id'] = (
        incoming['assignment_type_id'], outgoing['assignment_type_id'])
    assert not gaps(data)


def test_unrelated_dates_and_services_do_not_create_a_transfer(h):
    row = handover(h)
    activate(h, row)
    w = h.shift(h.workspace(end='2026-10-14'), '2026-10-09T08:00:00+02:00', '2026-10-09T11:29:00+02:00')['workspace']
    w = h.shift(w, '2026-10-12T11:30:00+02:00', '2026-10-12T15:00:00+02:00', people=[h.seed['people'][1]],
                typ=row['settings'][KIND]['to_type_id'])['workspace']
    data = h.snapshot(w)
    assert not gaps(data)
    feasible(data, solve(data, 11))
    h.lifecycle(w, 'submit')


def test_static_singleton_is_rejected(h):
    row = handover(h, who={'conditions': [{'field': 'person_ids', 'values': h.seed['people'][:1]}]})
    rejected = propose(h, KIND, [row], status=422, catalogue_version=2)
    assert 'two different people' in str(rejected['error']['details'])


def test_static_person_ceiling_accounts_for_exclusions_and_dynamic_groups():
    from packages.domain.handover import pool_issues

    def issues(*conditions, match='all'):
        return list(pool_issues([{'who': {'match': match, 'conditions': conditions}}], {'group': {}}))

    named = {'field': 'person_ids', 'values': ['first', 'second']}
    single = {'field': 'person_ids', 'values': ['first']}
    dynamic = {'field': 'person_ids', 'values': ['group']}
    assert issues(named, {**single, 'op': 'none'})
    assert issues(single, dynamic)
    assert not issues(single, dynamic, match='any')
    assert not issues(named, dynamic)
    assert not issues(dynamic)


def scheduled(h, row, *, duplicate=None, outgoing_end='12:00'):
    w = h.workspace()
    for side, (start, end, typ) in enumerate([
            ('08:00', outgoing_end, h.seed['type']), ('11:30', '15:00', row['settings'][KIND]['to_type_id'])]):
        for n in range(2 if duplicate == side else 1):
            w = h.shift(w, f'2026-10-04T{start}:00+02:00', f'2026-10-04T{end}:00+02:00',
                        typ=typ, people=[h.seed['people'][2 if n else side]])['workspace']
    return w


def share_duty(data, duty, service):
    for source in (duty['type_snapshot'], data['types'][duty['assignment_type_id']]):
        source['definition'].update(allow_shared_services=True, shared_duty_reason='Shared handover')
    duty['service_ids'] = [*duty['service_ids'], service]


@pytest.mark.parametrize('side', ['from_type_id', 'to_type_id'])
def test_where_on_only_one_duty_blocks_approval(h, side):
    row = handover(h)
    row['where']['conditions'].append({'field': 'assignment_type_ids', 'values': [row['settings'][KIND][side]]})
    scheduled(h, row, outgoing_end='11:29')
    policy = propose(h, KIND, [row], catalogue_version=2)['record']
    decision = {'reason': 'Independent review', 'acknowledge_unresolved': True}
    rejected = h.command('approver', 'policy.activate', decision, policy['id'], policy['revision'], status=409)
    assert rejected['error']['code'] == 'HANDOVER_AMBIGUOUS'
    assert 'Where' in rejected['error']['message']


@pytest.mark.parametrize('side', ['from_type_id', 'to_type_id'])
def test_where_on_only_one_duty_cannot_erase_a_scheduled_transfer(h, side):
    from packages.domain.generation import generate

    row = handover(h)
    row['where']['conditions'].append({'field': 'assignment_type_ids', 'values': [row['settings'][KIND][side]]})
    activate(h, row)
    w = scheduled(h, row, outgoing_end='11:29')
    data = h.snapshot(w)
    for sid in data['focus_ids']:
        scoped = {**data, 'generation_session_ids': [sid]}
        [error] = [f for f in evaluate(scoped)['findings'] if f['code'] == 'HANDOVER_AMBIGUOUS']
        assert error['shift_id'] == sid and error['severity'] == 'error'
        assert error['detail']['affected_shift_ids'] == sorted(data['focus_ids'])
        assert 'Where' in error['message']
        result = solve(scoped, 11, diagnostic_proposal=True)
        assert (result['status'], result['solver_status']) == ('invalid_inputs', 'UNKNOWN')
        assert any(i['code'] == error['code'] for i in result['issues'])
        assert generate(scoped, 5)['status'] == 'invalid_inputs'
    refusal = h.lifecycle(w, 'submit', status=422)['error']
    assert any(f['code'] == error['code'] for f in refusal['details']['findings'])
    for duty in data['shifts']:
        for flag in ('closed', 'cancelled'):
            duty[flag] = True
            assert not any(f['code'] == error['code'] for f in evaluate(data)['findings'])
            duty[flag] = False


@pytest.mark.parametrize('side', [0, 1])
def test_where_can_narrow_duplicate_bookings_but_must_select_both_slots(h, side):
    row = handover(h)
    extra = h.seed['services'][1]
    row['where']['conditions'].append({'field': 'service_ids', 'values': [extra]})
    activate(h, row)
    data = h.snapshot(scheduled(h, row, duplicate=side, outgoing_end='11:29'))
    first, second, duplicate = sorted(data['shifts'], key=lambda s: h.seed['people'].index(s['participants'][0]['person_id']))

    def findings():
        return [f for f in evaluate(data)['findings'] if f['code'].startswith('HANDOVER_')]

    assert not findings()
    share_duty(data, (first, second)[side], extra)
    [problem] = findings()
    assert problem['code'] == 'HANDOVER_AMBIGUOUS' and 'Where' in problem['message']
    assert solve(data, 11)['status'] == 'invalid_inputs'
    share_duty(data, (first, second)[1 - side], extra)
    [gap] = findings()
    assert gap['code'] == 'HANDOVER_OVERLAP'
    assert gap['detail']['affected_shift_ids'] == [first['id'], second['id']]
    assert duplicate['id'] not in gap['detail']['affected_shift_ids']
    assert solve(data, 11)['solver_status'] == 'INFEASIBLE'


@pytest.mark.parametrize('side', [0, 1])
def test_ambiguous_slot_never_chooses_a_pair(h, side):
    row = handover(h)
    activate(h, row)
    w = scheduled(h, row, duplicate=side)
    data = h.snapshot(w)
    for sid in data['focus_ids']:
        scoped = {**data, 'generation_session_ids': [sid]}
        [error] = [f for f in finding_observations(evaluate(scoped)) if f['code'] == 'HANDOVER_AMBIGUOUS']
        assert error['shift_id'] == sid and error['detail']['affected_shift_ids'] == sorted(data['focus_ids'])
        result = solve(scoped, 11, feasibility_only=True)
        assert result['status'] == 'invalid_inputs' and any(i['code'] == error['code'] for i in result['issues'])
        assert result['solver_status'] == 'UNKNOWN'
    refusal = h.lifecycle(w, 'submit', status=422)['error']
    assert any(f['code'] == 'HANDOVER_AMBIGUOUS' for f in refusal['details']['findings'])


def test_ambiguous_transfer_blocks_approval_even_with_acknowledgement(h):
    from apps.worker.main import process_one
    from tests.test_contextual_feasibility import use_checked_activation

    row = handover(h)
    w = scheduled(h, row, duplicate=0)
    policy = propose(h, KIND, [row], catalogue_version=2)['record']
    decision = {'reason': 'Independent review', 'acknowledge_unresolved': True}
    rejected = h.command('approver', 'policy.activate', decision, policy['id'], policy['revision'], status=409)
    assert rejected['error']['code'] == 'HANDOVER_AMBIGUOUS'
    use_checked_activation(h)
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    rejected = h.command('approver', 'policy.activate', {**decision, 'check_job_ids': [job['id']]},
                         policy['id'], policy['revision'], status=409)
    assert rejected['error']['code'] == 'RULE_CHECK_FAILED'


def test_parallel_services_unrelated_intervals_and_cancellations(h):
    row = handover(h)
    activate(h, row)
    w = scheduled(h, row, outgoing_end='11:29')
    data = h.snapshot(w)
    outgoing, incoming = sorted(data['shifts'], key=lambda duty: aware(duty['start']))
    # An unrelated intervening duty and a concurrent duty for another clinic cannot mask the gap.
    other = h.shift(w, '2026-10-04T09:00:00+02:00', '2026-10-04T11:20:00+02:00', people=[])['workspace']
    other = h.shift(other, service=1, people=[])['workspace']
    parallel = h.snapshot(other)
    [gap] = gaps(parallel)
    assert set(gap['detail']['affected_shift_ids']) == {outgoing['id'], incoming['id']}
    assert solve(parallel, 11, feasibility_only=True)['solver_status'] == 'INFEASIBLE'
    for field in ('cancelled', 'closed'):
        for duty in (outgoing, incoming):
            duty[field] = True
            assert not gaps(data)
            duty[field] = False
    incoming['service_ids'] = [h.seed['services'][1]]
    assert not gaps(data)


def test_count_each_configured_service_once_at_a_shared_boundary(h):
    from packages.domain.rota_summary import issue_key, rota_summary, with_fix_list_context

    first, second = h.seed['services'][:2]
    row = handover(h)
    other = line(**{k: v for k, v in row.items() if k not in ('id', 'settings')},
                 settings={KIND: {**row['settings'][KIND], 'service_id': second}})
    approve(h, propose(h, KIND, [row, other], catalogue_version=2)['record'])
    data = h.snapshot(scheduled(h, row, outgoing_end='11:29'))
    for duty in data['shifts']:
        share_duty(data, duty, second)
    visible = [f for f in evaluate(data)['findings'] if f['code'] == 'HANDOVER_OVERLAP']
    assert sorted(f['detail']['service_id'] for f in visible) == sorted((first, second))
    assert len({issue_key(f) for f in visible}) == 2
    assert len(gaps(data)) == 2
    check = with_fix_list_context(evaluate(data), data)
    summary = rota_summary(check)
    keys = {issue_key(f): f['detail']['service_id'] for f in visible}
    assert summary['repair_counts'] == rota_summary(check, compact=True)['repair_counts']
    assert summary['repair_counts']['blocking_tasks'] == len(summary['repair_tasks']) == 2
    assert {o['issue_key'] for o in summary['observations']} == keys.keys()
    assert {f['key'] for f in summary['findings']} == keys.keys()
    assert {tuple(t['finding_keys']) for t in summary['repair_tasks']} == {(k,) for k in keys}
    for finding in summary['findings']:
        [hint] = finding['fix_hints']
        assert hint['prefill']['service_ids'] == [keys[finding['key']]]
        assert sorted(hint['prefill']['shift_ids']) == sorted(data['focus_ids'])
    assert {tuple(c['finding_keys']) for c in summary['fix_list']['causes']} == {(k,) for k in keys}
    for duty in data['shifts']:
        duty['locked'] = True
    result = solve(data, 11, diagnostic_proposal=True)
    assert {issue_key(i) for i in result['issues']} == keys.keys()


@pytest.mark.parametrize('published', [False, True])
def test_protected_transfer_reports_actual_meeting_and_stays_hard(h, published):
    from packages.domain.cp_sat import generate

    row = handover(h)
    rule = activate(h, row)
    w = scheduled(h, row, outgoing_end='11:44')
    ids = [s['id'] for s in sorted(h.detail(w)['shifts'], key=lambda s: aware(s['start']))]
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'action': 'lock',
        'shift_ids': ids[1:] if published else ids, 'reason': 'Keep scheduled duties'}, revision=w['revision'])['workspace']
    data = h.snapshot(w)
    outgoing, incoming = sorted(data['shifts'], key=lambda s: aware(s['start']))
    assert incoming['locked']
    if published:
        outgoing['workspace_id'] = 'published'
        data['focus_ids'] = [incoming['id']]
    else:
        assert outgoing['locked']
    progress = []
    prepared = generate(data, 5, workers=1, feasibility_only=True, progress=progress.append, _on_model=lambda model: None)
    assert (prepared['status'], prepared['solver_status']) == ('model_ready', 'UNKNOWN')
    assert any(i['classification'] == 'protected' and i['code'] == 'HANDOVER_OVERLAP'
               for p in progress for i in p.get('precheck_issues', []))
    for result in (prepared, solve(data, 11), solve(data, 11, diagnostic_proposal=True),
                   solve(data, 11, feasibility_only=True)):
        [issue] = [i for i in result['issues'] if i['code'] == 'HANDOVER_OVERLAP']
        assert issue['protected'] and issue['rule_id'] == rule['id']
        assert issue['detail']['affected_shift_ids'] == [outgoing['id'], incoming['id']]
        assert issue['detail']['line'] == 0 and aware(issue['start']) == aware(incoming['start'])
        assert (issue['detail']['minimum_minutes'], issue['detail']['observed_minutes']) == (15, 14)
        assert issue['message'].count('(locked)') == (1 if published else 2)
        assert ('(published)' in issue['message']) == published
        for words in ('08:00', '11:30', '14', '15', 'line 1', 'cannot change'):
            assert words in issue['message']
        if result is not prepared:
            assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_published_handover_review_explains_protected_assignments(h):
    from apps.worker.main import process_one

    row = handover(h)
    published = h.publish(scheduled(h, row, outgoing_end='11:44'))['workspace']
    policy = propose(h, KIND, [row], catalogue_version=2)['record']
    job = h.command('approver', 'job.create', {'workspace_id': published['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=published['revision'])['job']
    assert process_one(h.app.state.engine)
    result = h.get('approver', f"/api/jobs/{job['id']}")['job']['result']
    assert result['checks']['proposed']['solver_status'] == 'INFEASIBLE'
    [issue] = [i for i in result['checks']['proposed']['issues'] if i['code'] == 'HANDOVER_OVERLAP']
    assert issue['protected'] and 'published' in issue['message']
    [conflict] = result['protected_assignment_conflicts']
    assert conflict['detail']['transfer_id'] == issue['detail']['transfer_id']
    assert conflict['detail']['observed_minutes'] == 14


@pytest.mark.parametrize('editable', [0, 1])
def test_repairable_transfer_is_not_a_protected_conflict(h, editable):
    from packages.domain.generation import generate

    row = handover(h)
    activate(h, row)
    data = h.snapshot(scheduled(h, row))
    sides = sorted(data['shifts'], key=lambda s: aware(s['start']))
    sides[editable]['participants'] = []
    sides[1 - editable]['locked'] = True
    assert gaps(data)
    for result in (solve(data, 11), generate(data, 5, deterministic=True)):
        feasible(data, result)
        assert not any(i['code'] == 'HANDOVER_OVERLAP' for i in result.get('issues', []))
        assert {a['shift_id'] for a in result['additions']} == {sides[editable]['id']}


def test_overlap_crossing_midnight_uses_incoming_day_and_clock(h):
    from tests.test_date_set_calendars import date_set

    days = date_set(h, '2026-10-05', '2026-10-05')
    row = handover(h, departure='21:00', arrival='00:05', days_before=1, weekdays=[0], start_time='00:05',
                   end_time='00:06', starts_on='2026-10-05')
    row['where']['conditions'].append({'field': 'date', 'op': 'is', 'value': '2026-10-05'})
    row['where']['conditions'].append({'field': 'date_set_ids', 'values': [days['id']]})
    activate(h, row)
    w = h.shift(h.workspace(), '2026-10-04T21:00:00+02:00', '2026-10-05T00:20:00+02:00')['workspace']
    w = h.shift(w, '2026-10-05T00:05:00+02:00', '2026-10-05T05:00:00+02:00', people=[h.seed['people'][1]],
                typ=row['settings'][KIND]['to_type_id'])['workspace']
    data = h.snapshot(w)
    assert not gaps(data)
    feasible(data, solve(data, 11))
    outgoing = min(data['shifts'], key=lambda duty: aware(duty['start']))
    outgoing['end'] = outgoing['participants'][0]['end'] = '2026-10-05T00:19:00+02:00'
    assert len(gaps(data)) == 1
    assert solve(data, 11, feasibility_only=True)['solver_status'] == 'INFEASIBLE'


@pytest.mark.parametrize('day,offset', [('2027-03-14', '-05:00'), ('2026-11-01', '-04:00')])
def test_elapsed_minutes_across_both_clock_changes(h, day, offset):
    from tests.golden_checks import place

    row = handover(h, departure='00:30', arrival='01:55')
    activate(h, row)
    data = h.snapshot(scheduled(h, row))
    data['organisation']['timezone'] = 'America/New_York'
    incoming_start = aware(f'{day}T01:55:00{offset}')
    data['workspace'].update(starts_on=day, ends_on=(incoming_start.date() + timedelta(days=1)).isoformat())
    outgoing, incoming = sorted(data['shifts'], key=lambda duty: aware(duty['start']))
    outgoing['start'] = f'{day}T00:30:00{offset}'
    incoming.update(start=incoming_start.isoformat(), end=(incoming_start + timedelta(hours=4)).isoformat())
    place(data, incoming['id'], h.seed['people'][1:2])
    for minutes in (14, 15):
        outgoing['end'] = (incoming_start + timedelta(minutes=minutes)).isoformat()
        place(data, outgoing['id'], h.seed['people'][:1])
        assert bool(gaps(data)) == (minutes == 14)
        result = solve(data, 11, feasibility_only=True)
        assert result['solver_status'] in ({'FEASIBLE', 'OPTIMAL'} if minutes == 15 else {'INFEASIBLE'})


def test_repeated_hour_cannot_reverse_the_order_of_a_transfer(h):
    from tests.golden_checks import place

    row = handover(h, departure='01:10', arrival='01:55')
    activate(h, row)
    data = h.snapshot(scheduled(h, row))
    data['organisation']['timezone'] = 'America/New_York'
    data['workspace'].update(starts_on='2026-11-01', ends_on='2026-11-02')
    outgoing, incoming = sorted(data['shifts'], key=lambda duty: aware(duty['start']))
    outgoing.update(start='2026-11-01T01:10:00-05:00', end='2026-11-01T02:00:00-05:00')
    incoming.update(start='2026-11-01T01:55:00-04:00', end='2026-11-01T04:00:00-05:00')
    for duty, person in zip((outgoing, incoming), h.seed['people']):
        place(data, duty['id'], [person])
    assert any(f['code'] == 'HANDOVER_AMBIGUOUS' for f in evaluate(data)['findings'])
    assert solve(data, 11, feasibility_only=True)['status'] == 'invalid_inputs'


def test_named_and_rank_lines_cannot_mix_or_weaken_each_other(h):
    first, second, third = h.seed['people']
    broad = handover(h, who={'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]})
    named = line(**{k: v for k, v in broad.items() if k not in ('id', 'who', 'numbers')},
                 who={'conditions': [{'field': 'person_ids', 'values': [first, third]}]},
                 numbers={'min': {'value': 10, 'level': 'mandatory'}})
    approve(h, propose(h, KIND, [broad, named], catalogue_version=2)['record'])
    w = scheduled(h, broad, outgoing_end='11:44')
    data = h.snapshot(w)
    outgoing, incoming = sorted(data['shifts'], key=lambda duty: aware(duty['start']))
    [visible] = [f for f in evaluate(data)['findings'] if f['code'] == 'HANDOVER_OVERLAP']
    assert visible['detail']['minimum_minutes'] == 15
    assert sorted(f['detail']['minimum_minutes'] for f in gaps(data)) == [10, 15]
    incoming['participants'][0]['person_id'] = third
    assert [f['detail']['minimum_minutes'] for f in gaps(data)] == [15]
    assert solve(data, 11)['solver_status'] == 'INFEASIBLE'
    outgoing['end'] = outgoing['participants'][0]['end'] = '2026-10-04T11:45:00+02:00'
    assert not gaps(data)
    feasible(data, solve(data, 11))
    incoming['participants'][0].update(person_id=second, fixed=True)
    assert [f['detail']['minimum_minutes'] for f in gaps(data)] == [10]
    assert solve(data, 11, feasibility_only=True)['solver_status'] == 'INFEASIBLE'


def test_people_from_separate_lines_cannot_make_one_qualified_pair(h):
    first, second, third = h.seed['people']
    left = handover(h, who={'conditions': [{'field': 'person_ids', 'values': [first, third]}]})
    right = line(**{k: v for k, v in left.items() if k not in ('id', 'who')},
                 who={'conditions': [{'field': 'person_ids', 'values': [second, third]}]})
    approve(h, propose(h, KIND, [left, right], catalogue_version=2)['record'])
    data = h.snapshot(scheduled(h, left))
    for duty in data['shifts']:
        duty['participants'][0]['fixed'] = True
    assert len(gaps(data)) == 2
    assert solve(data, 11, feasibility_only=True)['solver_status'] == 'INFEASIBLE'


def test_dynamic_rank_shortage_is_a_hard_gap_even_for_empty_duties(h):
    row = handover(h, who={'conditions': [{'field': 'category_ids', 'values': [h.seed['trainee_category']]}]})
    preview = h.client('coordinator').post(f'/api/rules/catalogue/{KIND}/check',
                                           json={'catalogue_version': 2, 'lines': [row]}).json()
    assert not preview['issues']
    assert any(w['kind'] == 'pool_shortfall' and w['eligible_people'] == 0 for w in preview['warnings'])
    activate(h, row)
    w = scheduled(h, row)
    data = h.snapshot(w)
    for duty in data['shifts']:
        duty['participants'] = []
    assert len(gaps(data)) == 1
    assert solve(data, 11, diagnostic_proposal=True)['solver_status'] == 'INFEASIBLE'
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_previous_handover_checks_and_proposals_are_stale():
    from apps.api.services.jobs import application_recheckable
    from apps.api.snapshots import _obsolete_published_check
    from packages.domain.generation import ALGORITHM_VERSION
    from packages.domain.input_manifest import digest, toolchain

    current = toolchain(7)
    assert application_recheckable({'input_manifest': {'components': {'toolchain': digest(current)}},
                                    'quota_policy_limit': 7}, {})
    for validator in ('manual-core-65', 'manual-core-66', 'manual-core-67', 'manual-core-68', 'manual-core-69', 'manual-core-70',
                      'manual-core-71', 'manual-core-72', 'manual-core-73', 'manual-core-74', 'manual-core-90', 'manual-core-91', 'manual-core-92', 'manual-core-93', 'manual-core-94', 'manual-core-95'):
        old = digest({**current, 'validator': validator})
        snapshot = {'input_manifest': {'components': {'toolchain': old}}, 'quota_policy_limit': 7}
        assert not application_recheckable(snapshot, {})
    cp = {'generation_engine': 'cp_sat', 'compiler_version': current['compiler']}
    assert application_recheckable(cp, {'algorithm_version': current['compiler']})
    for compiler in ('cp-sat-56', 'cp-sat-57', 'cp-sat-58', 'cp-sat-59', 'cp-sat-60', 'cp-sat-61', 'cp-sat-62', 'cp-sat-63', 'cp-sat-64',
                     'cp-sat-69', 'cp-sat-73', 'cp-sat-74', 'cp-sat-90', 'cp-sat-91', 'cp-sat-92', 'cp-sat-93', 'cp-sat-94', 'cp-sat-95'):
        assert not application_recheckable({'generation_engine': 'cp_sat', 'compiler_version': compiler},
                                           {'algorithm_version': compiler})
        assert not application_recheckable({**cp, 'compiler_version': compiler}, {'algorithm_version': current['compiler']})
        assert not application_recheckable(cp, {'algorithm_version': compiler})
    assert application_recheckable({}, {'algorithm_version': ALGORITHM_VERSION})
    for algorithm in ('bounded-greedy-46', 'bounded-greedy-47', 'bounded-greedy-48', 'bounded-greedy-49', 'bounded-greedy-50',
                      'bounded-greedy-51', 'bounded-greedy-52', 'bounded-greedy-53', 'bounded-greedy-70', 'bounded-greedy-71', 'bounded-greedy-72', 'bounded-greedy-73', 'bounded-greedy-74', 'bounded-greedy-75'):
        assert not application_recheckable({}, {'algorithm_version': algorithm})
    assert _obsolete_published_check({'scope': 'published_changes', 'published_check_version': 6})
    assert _obsolete_published_check({'scope': 'published_changes', 'published_check_version': 7})
    assert _obsolete_published_check({'scope': 'published_changes', 'published_check_version': 8})


def test_pre_handover_validation_cannot_certify_an_unchanged_rota(h):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services.rota_summary import current_check

    row = handover(h)
    activate(h, row)
    w = scheduled(h, row)
    h.lifecycle(w, 'validate')
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, w['id'])
        token = workspace.validation['fingerprint']
        assert current_check(db, workspace, token)
        db.expunge(workspace)
        for previous in ('manual-core-69', 'manual-core-70', 'manual-core-71', 'manual-core-72', 'manual-core-73', 'manual-core-74', 'manual-core-90', 'manual-core-91', 'manual-core-92', 'manual-core-93', 'manual-core-94', 'manual-core-95'):
            workspace.validation = {**workspace.validation, 'engine_version': previous}
            assert not current_check(db, workspace, token)


@pytest.mark.parametrize('previous', ['bounded-greedy-49', 'cp-sat-60', 'bounded-greedy-50', 'cp-sat-61',
                                      'bounded-greedy-51', 'cp-sat-62', 'bounded-greedy-52', 'cp-sat-63', 'cp-sat-64',
                                      'bounded-greedy-53', 'cp-sat-69', 'cp-sat-73', 'cp-sat-74',
                                      'bounded-greedy-70', 'bounded-greedy-71', 'bounded-greedy-72', 'bounded-greedy-73', 'bounded-greedy-74', 'bounded-greedy-75', 'cp-sat-90', 'cp-sat-91', 'cp-sat-92', 'cp-sat-93', 'cp-sat-94', 'cp-sat-95'])
def test_pre_handover_job_cannot_be_applied(h, previous):
    assert_stale_job_refused(h, previous)


def assert_stale_job_refused(h, previous):
    """A run from `previous` is stale and refused by Apply; the same run on the current scheduler applies."""
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.worker.main import process_one
    from tests.test_scoped_job_inputs import apply
    from tests.test_template_scheduler_audit import use_cp_sat

    if previous.startswith('cp-sat-'):
        use_cp_sat(h)
    w = h.shift(h.workspace(), people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    path = '/api/jobs/' + job['id']
    current = h.get('coordinator', path)['job']
    assert current['status'] == 'succeeded' and not current['result_stale']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        snapshot, result = row.input_snapshot, row.result
        assert result['algorithm_version'] != previous
        if previous.startswith('cp-sat-'):
            row.input_snapshot = {**snapshot, 'compiler_version': previous}
        row.result = {**result, 'algorithm_version': previous}
    before = h.detail(w)['shifts']
    assert h.get('coordinator', path)['job']['result_stale']
    assert apply(h, w, job, status=409)['error']['code'] == 'STALE_SCHEDULER'
    assert h.detail(w)['shifts'] == before
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.input_snapshot, row.result = snapshot, result
    assert not h.get('coordinator', path)['job']['result_stale']
    apply(h, w, job)
    assert h.detail(w)['shifts'][0]['participants']


@pytest.mark.parametrize('side', [0, 1])
def test_amendment_rechecks_handover_only_skill(h, side):
    skill = h.configure('capabilities', {'name': 'Transfer qualification', 'starts_on': '2026-01-01'})['record']
    grants = [h.command('credentialer', 'grant.create', {
        'person_id': pid, 'capability_id': skill['id'], 'starts_on': '2026-01-01',
        'evidence': 'Synthetic handover evidence'})['record'] for pid in h.seed['people'][:2]]
    row = handover(h, who={'conditions': [{'field': 'capability_ids', 'values': [skill['id']]}]})
    activate(h, row)
    published = h.publish(scheduled(h, row))
    draft = h.workspace(base=published['publication_id'])
    pair = {s['id'] for s in h.detail(draft)['shifts']}
    assert len(pair) == 2
    assert h.lifecycle(draft, 'validate')['validation']['retained_checks']['session_count'] == 2
    grant = grants[side]
    revoked = h.command('credentialer', 'grant.revoke', {'ends_on': None, 'reason': 'Qualification withdrawn'},
                        grant['id'], grant['revision'])['record']
    check = h.lifecycle(draft, 'validate')['validation']
    assert not check['valid'] and check['retained_checks']['session_count'] == 0
    [gap] = [f for f in finding_observations(check) if f['severity'] == 'error']
    assert gap['code'] == 'HANDOVER_OVERLAP' and set(gap['detail']['affected_shift_ids']) == pair
    assert h.lifecycle(draft, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    restored = h.command('credentialer', 'grant.restore', {
        'starts_on': grant['starts_on'], 'ends_on': None, 'reason': 'Qualification confirmed'},
        revoked['id'], revoked['revision'])['record']
    sent = h.lifecycle(draft, 'submit')
    assert sent['validation']['valid']
    submitted = sent['workspace']
    h.command('credentialer', 'grant.revoke', {'ends_on': None, 'reason': 'Qualification withdrawn during review'},
              restored['id'], restored['revision'])
    review = h.get('approver', f"/api/workspaces/{submitted['id']}/review")
    assert any(f['code'] == 'HANDOVER_OVERLAP' for f in review['workspace']['validation']['findings'])
    assert h.lifecycle(submitted, 'approve', 'approver', status=409)['error']['code'] == 'STALE_INPUTS'


@pytest.mark.parametrize('locked', [False, True])
def test_greedy_rejects_short_handover(h, locked):
    from packages.domain.generation import generate

    row = handover(h)
    activate(h, row)
    data = h.snapshot(scheduled(h, row, outgoing_end='11:44'))
    for duty in data['shifts']:
        duty['locked'] = locked
    result = generate(data, 5, deterministic=True)
    assert (result['status'], result.get('solver_status')) == ('requirements_conflict', 'INFEASIBLE')
    assert not result.get('additions') and not result.get('removals')
    [issue] = [i for i in result['issues'] if i['code'] == 'HANDOVER_OVERLAP']
    assert issue['protected'] is locked
    assert (issue['detail']['observed_minutes'], issue['detail']['minimum_minutes']) == (14, 15)
    if locked:
        assert issue['message'].count('(locked)') == 2 and 'cannot change' in issue['message']


@pytest.mark.parametrize('side', [0, 1])
def test_incremental_handover_keeps_independent_transfers(h, side):
    from packages.domain.generation import Recheck, deficit_score
    from tests.test_generation_recheck import decisions

    row = handover(h)
    activate(h, row)
    w = scheduled(h, row)
    for start, end, typ in [('08:00', '12:00', h.seed['type']), ('11:30', '15:00', row['settings'][KIND]['to_type_id'])]:
        w = h.shift(w, f'2026-10-06T{start}:00+02:00', f'2026-10-06T{end}:00+02:00', typ=typ, people=[])['workspace']
    data = h.snapshot(w)
    duty = sorted(data['shifts'], key=lambda s: s['start'])[side]
    participant = duty['participants'].pop()
    assert len({f['detail']['transfer_id'] for f in gaps(data)}) == 2
    recheck = Recheck(data)
    for add in (True, False):
        if add:
            duty['participants'].append(participant)
        else:
            duty['participants'].pop()
        trial = recheck.trial([duty], {participant['person_id']})
        whole = evaluate(data)
        assert deficit_score(trial) == deficit_score(whole)
        assert decisions(trial) == decisions(whole)
        recheck.accept(trial)
        assert decisions(recheck.result()) == decisions(whole)


@pytest.mark.parametrize('outcome', ['expired', 'unknown_time_limit', 'unavailable', 'requirements_conflict'])
def test_greedy_rejects_unproven_handover_without_inventing_infeasibility(h, monkeypatch, outcome):
    from packages.domain import cp_sat, generation
    from packages.domain.generation_outcome import generation_outcome

    row = handover(h)
    activate(h, row)
    data = h.snapshot(scheduled(h, row, outgoing_end='11:44'))
    for duty in data['shifts']:
        duty['locked'] = True

    def interrupted(*args, **kwargs):
        assert outcome != 'expired'
        if outcome == 'unavailable':
            raise ImportError('Synthetic unavailable solver')
        return {'status': outcome, 'solver_status': 'UNKNOWN'}

    monkeypatch.setattr(cp_sat, 'generate', interrupted)
    result = generation.generate(data, 0 if outcome == 'expired' else 5)
    assert result['status'] not in {'candidate_feasible', 'candidate_with_gaps', 'requirements_conflict'}
    assert result['solver_status'] == generation_outcome(result)['status'] == 'UNKNOWN'
    assert generation_outcome(result)['candidate'] == 'none'
    assert not result['additions'] and not result['removals']
    [issue] = result['issues']
    assert issue['protected'] and issue['message'].count('(locked)') == 2


def test_greedy_can_repair_a_full_incoming_duty_with_the_outgoing_duty_locked(h):
    from packages.domain.generation import generate

    first, second, other = h.seed['people']
    row = handover(h, who={'conditions': [{'field': 'person_ids', 'values': [first, second]}]})
    activate(h, row)
    data = h.snapshot(scheduled(h, row))
    outgoing, incoming = sorted(data['shifts'], key=lambda s: s['start'])
    outgoing['locked'] = True
    incoming['participants'][0].update(person_id=other, fixed=False)
    data['generation_options'] = {'mode': 'rebalance', 'shortlist_width': 0}
    assert gaps(data)
    result = generate(data, 5, deterministic=True)
    feasible(data, result)
    assert result['required_cover_repair']['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    assert [(a['shift_id'], a['participant']['person_id']) for a in result['additions']] == [(incoming['id'], second)]
    assert [(r['shift_id'], r['person_id']) for r in result['removals']] == [(incoming['id'], other)]


def test_handover_can_add_a_place_beyond_the_requested_staffing(h):
    """Capping a duty at its requested staffing must never block a mandatory handover."""
    first, second, other = h.seed['people']
    row = handover(h, who={'conditions': [{'field': 'person_ids', 'values': [first, second]}]})
    activate(h, row)
    data = h.snapshot(scheduled(h, row))
    outgoing, incoming = sorted(data['shifts'], key=lambda s: s['start'])
    outgoing['locked'] = True
    # The only requested place is already kept by someone who cannot take the handover.
    incoming['participants'][0].update(person_id=other, fixed=True)
    for source in (incoming['type_snapshot'], data['types'][incoming['assignment_type_id']]):
        source['definition']['requirements'][0]['maximum'] = 2
    assert gaps(data)
    result = solve(data, 11)
    feasible(data, result)
    assert [(a['shift_id'], a['participant']['person_id']) for a in result['additions']] == [(incoming['id'], second)]
    assert not result['removals']
