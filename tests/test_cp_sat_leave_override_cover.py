"""A booking kept during leave with a typed reason is cover for the check, CP-SAT and the basic scheduler alike (#4838).

The reason belongs to that one booking. It never places anybody on an open duty during leave.
"""
import copy

import pytest

from packages.domain import cp_sat, generation
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import DEPARTMENT, RANK, participant, policy, snapshot, uid

REASON = 'Synthetic reviewed reason'
P0, P1, P2 = uid('p0'), uid('p1'), uid('p2')
D0, D1 = uid('d0'), uid('d1')
TRAINEE, SKILL = uid('trainee-rank'), uid('skill')
SCHEDULERS = {'cp-sat': cp_sat.generate, 'basic': generation.generate}
SINCE = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}

both = pytest.mark.parametrize('scheduler', SCHEDULERS)
no_reason = pytest.mark.parametrize('reason', [None, '', '   ', ' x '], ids=['none', 'empty', 'spaces', 'too-short'])


def rota(kept, *, cover, people=2, duties=1, leave_days=(0,), rules=(), trainees=(), supervisors=()):
    """Day duties. `kept` is (duty, person, reason); P0 is on approved leave on `leave_days`."""
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': people, 'duties': [[n, 'day'] for n in range(duties)],
                     'rules': [], 'leave': [[0, day] for day in leave_days], 'cover': {'day': list(cover)}, 'placed': []})
    data['generation_options'] = {'mode': 'fill_gaps'}
    data['policies'] = list(rules)
    for sid, pid, reason in kept:
        duty = next(row for row in data['shifts'] if row['id'] == sid)
        role = 'trainee' if pid in trainees else 'supervisor' if pid in supervisors else 'staff'
        duty['participants'].append({**participant(sid, pid, duty['start'], duty['end']), 'participation': role,
                                     'override_reason': reason})
    if trainees or supervisors:
        data['capabilities'][SKILL] = {'id': SKILL, 'name': 'Synthetic skill', **SINCE}
        data['categories'][TRAINEE] = {'id': TRAINEE, 'name': 'Synthetic trainee rank', **SINCE}
        for row in data['memberships']:
            row['category_id'] = TRAINEE if row['person_id'] in trainees else RANK
        data['grants'] = [{'id': uid('grant-' + pid), 'person_id': pid, 'department_id': DEPARTMENT, 'capability_id': SKILL,
                           'service_id': None, 'starts_on': '2020-01-01', 'ends_on': None, 'revoked': False}
                          for pid in supervisors]
        for definition in [*(row['definition'] for row in data['types'].values()),
                           *(row['type_snapshot']['definition'] for row in data['shifts'])]:
            definition['supervision'] = {'trainee_category_ids': [TRAINEE], 'capability_id': SKILL,
                                         'trainees_per_supervisor': 1, 'require_pairing': False}
    return data


def codes(data, sid=D0):
    return {f['code'] for f in finding_observations(evaluate(copy.deepcopy(data)))
            if f['severity'] == 'error' and f['shift_id'] == sid}


def solve(scheduler, data):
    """The result, the places it adds, and the finished rota. Kept bookings and the caller's snapshot never change."""
    before = copy.deepcopy(data)
    result = SCHEDULERS[scheduler](data, 5, deterministic=True)
    assert data == before
    assert result['removals'] == [], result
    assert all(not row['participant'].get('override_reason') for row in result['additions'])
    after = copy.deepcopy(data)
    for duty in after['shifts']:
        duty['participants'] += [row['participant'] for row in result['additions'] if row['shift_id'] == duty['id']]
    return result, sorted((row['shift_id'], row['participant']['person_id']) for row in result['additions']), after


def assert_complete(result, after):
    assert result['status'] == 'candidate_feasible', result
    assert not result.get('diagnostics'), 'The kept booking was still reported as a shortage'
    assert all(not codes(after, duty['id']) for duty in after['shifts'])


# An ordinary person

@both
@pytest.mark.parametrize('cover', [(1, 1), (1, 2)], ids=['full', 'room-for-one-more'])
def test_ordinary_person_kept_with_a_reason_is_cover(scheduler, cover):
    data = rota([(D0, P0, REASON)], cover=cover)
    assert codes(data) == set()
    result, added, after = solve(scheduler, data)
    assert_complete(result, after)
    assert added == []


@both
def test_ordinary_person_kept_with_a_reason_fills_one_of_two_places(scheduler):
    data = rota([(D0, P0, REASON)], cover=(2, 2), people=3)
    assert codes(data) == {'COVERAGE_GAP'}
    result, added, after = solve(scheduler, data)
    assert_complete(result, after)
    assert len(added) == 1


@both
def test_ordinary_person_kept_with_a_reason_fills_a_minimum_cover_rule(scheduler):
    data = rota([(D0, P0, REASON)], cover=(0, 2), rules=[policy('cover', {'kind': 'minimum_cover', 'minimum': 1})])
    assert codes(data) == set()
    result, added, after = solve(scheduler, data)
    assert_complete(result, after)
    assert added == []


@both
def test_ordinary_person_kept_during_an_away_rotation_with_a_reason_is_cover(scheduler):
    data = rota([(D0, P0, REASON)], cover=(1, 2), leave_days=())
    data['rotations'] = [{'id': uid('away'), 'person_id': P0, 'department_available': False,
                          'starts_on': '2027-06-14', 'ends_on': '2027-06-15'}]
    assert codes(data) == set()
    result, added, after = solve(scheduler, data)
    assert_complete(result, after)
    assert added == []


# A trainee, with and without a supervision rule

@both
def test_trainee_kept_with_a_reason_is_cover_beside_a_kept_supervisor(scheduler):
    data = rota([(D0, P0, REASON), (D0, P1, None)], cover=(2, 3), people=3, trainees={P0}, supervisors={P1})
    assert codes(data) == set()
    result, added, after = solve(scheduler, data)
    assert_complete(result, after)
    assert added == []


@both
def test_trainee_kept_with_a_reason_leaves_one_place_for_the_supervisor(scheduler):
    data = rota([(D0, P0, REASON)], cover=(2, 2), people=3, trainees={P0}, supervisors={P1})
    assert codes(data) == {'COVERAGE_GAP', 'SUPERVISION_GAP'}
    result, added, after = solve(scheduler, data)
    assert_complete(result, after)
    assert added == [(D0, P1)], 'Only the supervisor completes this duty'


def test_trainee_kept_with_a_reason_uses_up_the_supervisor():
    """One supervisor may have one trainee: the kept trainee is that one, so a second trainee cannot join."""
    data = rota([(D0, P0, REASON), (D0, P1, None)], cover=(3, 3), people=3, trainees={P0, P2}, supervisors={P1})
    assert codes(data) == {'COVERAGE_GAP'}
    result, added, _ = solve('cp-sat', data)
    assert result['status'] == 'requirements_conflict', result
    assert added == []


@both
@pytest.mark.parametrize('reason', [REASON, None], ids=['reason', 'none'])
def test_supervisor_kept_during_leave_supervises_only_with_a_reason(scheduler, reason):
    data = rota([(D0, P0, reason)], cover=(2 if reason else 1, 2), trainees={P1}, supervisors={P0})
    result, added, after = solve(scheduler, data)
    if reason:
        assert_complete(result, after)
        assert added == [(D0, P1)]
    else:
        assert added == [], 'A trainee was placed without a supervisor who counts'


# Without a real reason nothing changes

@both
@no_reason
def test_ordinary_person_kept_without_a_reason_is_not_cover(scheduler, reason):
    data = rota([(D0, P0, reason)], cover=(1, 2))
    assert codes(data) == {'COVERAGE_GAP', 'UNAVAILABLE'}
    _, added, after = solve(scheduler, data)
    assert added == [(D0, P1)], 'The place still needs somebody who is there'
    assert codes(after) == {'UNAVAILABLE'}


@no_reason
def test_trainee_kept_without_a_reason_is_not_cover(reason):
    data = rota([(D0, P0, reason), (D0, P1, None)], cover=(2, 3), people=3, trainees={P0}, supervisors={P1})
    assert codes(data) == {'COVERAGE_GAP', 'UNAVAILABLE'}
    for scheduler in SCHEDULERS:
        _, added, after = solve(scheduler, data)
        assert added == [(D0, P2)], scheduler
        assert codes(after) == {'UNAVAILABLE'}, scheduler


@both
def test_full_duty_kept_without_a_reason_keeps_its_gap(scheduler):
    result, added, after = solve(scheduler, rota([(D0, P0, None)], cover=(1, 1)))
    assert result['status'] != 'candidate_feasible', result
    assert added == []
    assert codes(after) == {'COVERAGE_GAP', 'UNAVAILABLE'}


# The reason belongs to one booking of one person

@both
def test_open_duty_during_leave_is_never_filled_by_the_person_on_leave(scheduler):
    result, added, _ = solve(scheduler, rota([], cover=(1, 1), people=1))
    assert result['status'] != 'candidate_feasible', result
    assert added == []


@both
@pytest.mark.parametrize('people', [1, 2], ids=['nobody-else', 'a-colleague'])
@pytest.mark.parametrize('trainees', [(), (P0,)], ids=['ordinary', 'trainee'])
def test_a_reason_on_one_duty_never_places_that_person_on_another(scheduler, people, trainees):
    """P0 is away on both days and kept, with a reason, on the first only."""
    data = rota([(D0, P0, REASON)], cover=(1, 1), people=people, duties=2, leave_days=(0, 1))
    if trainees:  # A trainee by rank, on a duty without a supervision rule.
        data['categories'][TRAINEE] = {'id': TRAINEE, 'name': 'Synthetic trainee rank', **SINCE}
        data['memberships'][0]['category_id'] = TRAINEE
    result, added, after = solve(scheduler, data)
    if people == 2:
        assert_complete(result, after)
        assert added == [(D1, P1)]
    else:
        assert result['status'] != 'candidate_feasible', result
        assert added == []


@both
def test_a_reason_never_frees_a_colleague_who_is_also_away(scheduler):
    data = rota([(D0, P0, REASON)], cover=(2, 2))
    data['availability'].append({**data['availability'][0], 'id': uid('leave-colleague'), 'person_id': P1})
    result, added, _ = solve(scheduler, data)
    assert result['status'] != 'candidate_feasible', result
    assert added == []


# What a reason cannot excuse in the check, it cannot excuse in the solver

@both
@pytest.mark.parametrize('kind, counts', [
    ('approved_leave', True), ('recorded_leave', True), ('actual_absence', True), ('protected_time', True),
    ('external_commitment', False), ('off_duty', False)])
def test_every_absence_kind_counts_as_in_the_check(scheduler, kind, counts):
    data = rota([(D0, P0, REASON)], cover=(1, 2))
    data['availability'][0]['kind'] = kind
    assert ('COVERAGE_GAP' not in codes(data)) is counts
    _, added, _ = solve(scheduler, data)
    assert added == ([] if counts else [(D0, P1)])


@both
def test_one_absence_that_cannot_be_excused_outweighs_the_leave(scheduler):
    data = rota([(D0, P0, REASON)], cover=(1, 2))
    data['availability'].append({**data['availability'][0], 'id': uid('elsewhere'), 'kind': 'external_commitment'})
    assert 'COVERAGE_GAP' in codes(data)
    assert solve(scheduler, data)[1] == [(D0, P1)]


@both
@pytest.mark.parametrize('forged', [False, True], ids=['no-exceptions', 'forged-exception'])
def test_a_reason_never_lifts_a_mandatory_restriction(scheduler, forged):
    rule = policy('no Mondays', {'kind': 'restriction', 'weekdays': [0]}, {'person_id': P0})
    assert rule['definition']['exception_allowed'] is False
    rule['definition']['exception_allowed'] = forged  # The contract refuses this; stored data still may not relax safety.
    data = rota([(D0, P0, REASON)], cover=(1, 2), rules=[rule])
    assert codes(data) == {'COVERAGE_GAP', 'RESTRICTION'}
    _, added, after = solve(scheduler, data)
    assert added == [(D0, P1)]
    assert codes(after) == {'RESTRICTION'}


@both
def test_an_overlapping_booking_counts_exactly_where_the_check_counts_it(scheduler):
    """P0 is kept, with reasons, on two overlapping duties. The check drops the reason on the duty that reports the overlap."""
    data = rota([(D0, P0, REASON), (D1, P0, REASON)], cover=(1, 2), duties=2)
    later = {'start': '2027-06-14T09:00:00+00:00', 'end': '2027-06-14T17:00:00+00:00'}
    data['shifts'][1].update(later)
    data['shifts'][1]['participants'][0].update(later)
    short = [sid for sid in (D0, D1) if 'COVERAGE_GAP' in codes(data, sid)]
    assert short == [sid for sid in (D0, D1) if 'TIME_OVERLAP' in codes(data, sid)] and len(short) == 1
    _, added, after = solve(scheduler, data)
    assert added == [(short[0], P1)]
    assert not any('COVERAGE_GAP' in codes(after, sid) for sid in (D0, D1))


# A proven shortage never stands where the kept rota is already a plan

MORNING, AFTERNOON = ('08:00', '12:00'), ('12:00', '16:00')


def hours(span):
    return {key: f'2027-06-14T{clock}:00+00:00' for key, clock in zip(('start', 'end'), span)}


def proven(result):
    """The cover shortages the run calls proven: (code, required, the most people who could be there)."""
    return [(row['code'], row['required'], row['available_upper_bound']) for row in result.get('diagnostics') or []
            if row['proven'] and row['code'].startswith('INSUFFICIENT_')]


def needed_in_the_morning(data):
    for definition in (data['types'][uid('day')]['definition'], data['shifts'][0]['type_snapshot']['definition']):
        definition['requirements'][0].update(from_minute=0, to_minute=240)


def assert_a_plan_without_shortage(data):
    assert codes(data) == set()
    result, added, after = solve('cp-sat', data)
    assert proven(result) == []
    assert_complete(result, after)
    assert added == []


@pytest.mark.parametrize('leave_days', [(0,), ()], ids=['leave', 'no-leave'])
def test_a_person_kept_outside_the_group_of_the_run_is_no_shortage(leave_days):
    """The run may place P1 only, who is away, and keeps everybody else where they are."""
    data = rota([(D0, P0, REASON)], cover=(1, 1), leave_days=leave_days)
    data['availability'].append({'id': uid('leave-colleague'), 'person_id': P1, 'kind': 'approved_leave',
                                 **hours(('08:00', '16:00'))})
    data['generation_scope'] = {'conditions': {'conditions': [{'field': 'person_ids', 'values': [P1]}]},
                                'protection': 'keep_existing'}
    assert_a_plan_without_shortage(data)


@pytest.mark.parametrize('leave_days', [(0,), ()], ids=['leave', 'no-leave'])
def test_a_supervisor_kept_outside_the_group_of_the_run_is_there_for_its_trainee(leave_days):
    data = rota([(D0, P0, REASON)], cover=(2, 2), leave_days=leave_days, trainees={P1}, supervisors={P0})
    data['generation_scope'] = {'conditions': {'conditions': [{'field': 'person_ids', 'values': [P1]}]},
                                'protection': 'keep_existing'}
    result, added, after = solve('cp-sat', data)
    assert proven(result) == []
    assert_complete(result, after)
    assert added == [(D0, P1)]


@pytest.mark.parametrize('leave_days', [(0,), ()], ids=['leave', 'no-leave'])
def test_a_break_outside_the_needed_hours_is_no_shortage(leave_days):
    data = rota([(D0, P0, REASON)], cover=(1, 1), people=1, leave_days=leave_days)
    needed_in_the_morning(data)
    data['shifts'][0]['participants'][0]['segments'] = [hours(MORNING), hours(('13:00', '16:00'))]
    assert_a_plan_without_shortage(data)


def test_two_kept_people_who_each_cover_a_part_are_no_shortage():
    data = rota([(D0, P0, REASON), (D0, P1, None)], cover=(1, 2), leave_days=())
    away = {'kind': 'external_commitment'}
    data['availability'] = [{'id': uid('morning'), 'person_id': P0, 'kind': 'approved_leave', **hours(MORNING)},
                            {'id': uid('afternoon'), 'person_id': P0, **away, **hours(AFTERNOON)},
                            {'id': uid('colleague'), 'person_id': P1, **away, **hours(MORNING)}]
    assert 'COVERAGE_GAP' not in codes(data)
    assert proven(solve('cp-sat', data)[0]) == []


def test_a_booking_the_run_may_move_is_still_a_plan():
    """This run would place P0 again without the reason, and cannot. The rota as it stands has no gap, so no shortage is proven."""
    data = rota([(D0, P0, REASON)], cover=(1, 1), people=1)
    data['generation_options'] = {'mode': 'rebalance'}
    assert codes(data) == set()
    assert proven(cp_sat.generate(copy.deepcopy(data), 5, deterministic=True)) == []


@pytest.mark.parametrize('case', ['no reason', 'one part open'])
def test_a_real_shortage_is_still_proven(case):
    data = rota([(D0, P0, None if case == 'no reason' else REASON)], cover=(1, 1), people=1)
    if case == 'one part open':
        data['availability'].append({'id': uid('afternoon'), 'person_id': P0, 'kind': 'external_commitment', **hours(AFTERNOON)})
    result = cp_sat.generate(copy.deepcopy(data), 5, deterministic=True)
    assert result['additions'] == [] and result['status'] != 'candidate_feasible'
    assert proven(result) == [('INSUFFICIENT_WHOLE_DUTY_CANDIDATES', 1, 0)]
