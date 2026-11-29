"""Session-local supervision levelling; CI runs these on the supported toolchain."""

import time
from uuid import uuid4

import pytest

from packages.contracts.schemas import CatalogueRule, SpreadEvenly
from packages.domain.supervision_levelling import levelled_finding, levelled_pairing


def test_spread_evenly_is_a_catalogue_line_with_a_configurable_gap():
    line = {'id': str(uuid4()), 'numbers': {'max': {'value': 1, 'level': 'mandatory'}},
            'settings': {'spread_evenly': {'holder': 'supervisors', 'within': 'session', 'mode': 'levelled'}}}
    rule = CatalogueRule(kind='catalogue', id='spread_evenly', catalogue_version=2,
                         settings={'spread_evenly': {'holder': 'supervisors', 'within': 'session', 'mode': 'levelled'}},
                         lines=[line])
    assert rule.lines[0].numbers['max'].value == 1
    assert SpreadEvenly(kind='spread_evenly', mode='maximum_gap', maximum_gap=7).maximum_gap == 7
    assert SpreadEvenly(kind='spread_evenly', mode='levelled', maximum_gap=0).maximum_gap == 0
    with pytest.raises(ValueError, match='maximum gap of 1 or less'):
        SpreadEvenly(kind='spread_evenly', mode='levelled', maximum_gap=2)


def test_five_trainees_and_three_supervisors_level_to_two_two_one():
    result = levelled_pairing(['t1', 't2', 't3', 't4', 't5'], ['s1', 's2', 's3'])
    assert sorted(result['counts'].values()) == [1, 2, 2]
    assert result['reason'] is None


def test_seven_trainees_and_three_supervisors_level_to_three_two_two():
    result = levelled_pairing([f't{i}' for i in range(7)], ['s1', 's2', 's3'])
    assert sorted(result['counts'].values()) == [2, 2, 3]
    assert result['reason'] is None


def test_allowed_rank_restrictions_are_respected_before_levelling():
    eligible = {'t1': {'s1'}, 't2': {'s1', 's2'}, 't3': {'s2', 's3'}, 't4': {'s2', 's3'}}
    result = levelled_pairing(list(eligible), ['s1', 's2', 's3'], eligible=eligible)
    assert result['reason'] is None
    assert all(result['assignment'][trainee] in supervisors for trainee, supervisors in eligible.items())
    assert max(result['counts'].values()) - min(result['counts'].values()) <= 1


def test_capacity_cap_reports_impossible_levelled_assignment():
    result = levelled_pairing([f't{i}' for i in range(5)], ['s1', 's2', 's3'],
                              capacities={'s1': 1, 's2': 1, 's3': 1})
    assert result['reason'] == 'capacity'


def test_solver_and_validator_share_the_same_levelled_result():
    trainees, supervisors = [f't{i}' for i in range(5)], ['s1', 's2', 's3']
    result = levelled_pairing(trainees, supervisors)
    assert levelled_finding(trainees, supervisors, result['assignment']) is None
    skewed = {**result['assignment'], 't1': 's1', 't2': 's1', 't3': 's1'}
    finding = levelled_finding(trainees, supervisors, skewed)
    assert finding and finding['reason'] == 'imbalance'
    strict = levelled_finding(trainees, supervisors, result['assignment'], maximum_gap=0)
    assert strict and strict['reason'] == 'unavoidable_gap'


@pytest.mark.parametrize('left,right,extra_trainee,symbolic,feasible', [
    (0, 1, None, False, True),
    (2, 0, None, False, False),
    (0, 2, False, False, False),
    (2, 0, True, False, True),
    (2, 0, False, True, False),
    (2, 0, True, True, True),
])
def test_weekly_spread_enforces_the_gap_only_for_comparable_supervisors(left, right, extra_trainee, symbolic, feasible):
    from ortools.sat.python import cp_model
    from packages.domain.cp_sat import add_weekly_spread

    model = cp_model.CpModel()
    policy = {'id': 'weekly', 'name': 'Weekly supervision', 'revision': 1,
              'definition': {'rule': {'kind': 'spread_evenly', 'within': 'calendar_week'}}}
    opportunities = [(1, {'first': ((), 1), 'second': ((), 1)})]
    if extra_trainee is not None:
        active = model.new_bool_var('extra_trainee')
        model.add(active == int(extra_trainee))
        opportunities.append((active, {'first': ((), 1)}))
    first = left
    if symbolic:
        first = model.new_int_var(0, 2, 'first_load')
        model.add(first == left)
    loads = {'first': {0: first}, 'second': {0: right}}

    add_weekly_spread(model, {}, policy, (), opportunities, loads, None, None, lambda: None)
    expected = cp_model.OPTIMAL if feasible else cp_model.INFEASIBLE
    assert cp_model.CpSolver().solve(model) == expected


def test_weekly_spread_balances_editable_duties_against_fixed_context(h):
    from packages.domain.validation import evaluate, finding_observations
    from tests.golden_checks import disabled, feasible, place, shift, solve

    trainee, preferred, other = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee,
        'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Supervised duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 3, 'maximum': 3}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
            'require_pairing': True}}})['record']
    scope = {'assignment_type_id': typ['id']}
    weekly = h.policy({'kind': 'spread_evenly', 'within': 'calendar_week'}, scope)
    h.policy({'kind': 'allocation_preference', 'priority': 9, 'supervisor_ids': [preferred]},
             {**scope, 'person_id': trainee}, severity='advisory')

    workspace = h.workspace()
    for day in (4, 5):
        workspace = h.shift(workspace, start=f'2026-10-{day:02}T08:00:00+03:00',
                            end=f'2026-10-{day:02}T12:00:00+03:00', typ=typ['id'], people=[])['workspace']
    skewed = h.snapshot(workspace)
    first, second = [row['id'] for row in sorted(skewed['shifts'], key=lambda row: row['start'])]
    for sid in (first, second):
        place(skewed, sid, [preferred, other, trainee])
        for participant in shift(skewed, sid)['participants']:
            if participant['person_id'] == trainee:
                participant.update(participation='trainee', supervisor_person_id=preferred)
            else:
                participant['participation'] = 'supervisor'

    def breaches(validation, key='findings'):
        return [f for f in finding_observations({'findings': validation[key]})
                if f['code'] == 'SUPERVISION_LEVEL' and f['rule_id'] == weekly['id'] and f['severity'] == 'error']

    [finding] = breaches(evaluate(skewed))
    detail = finding['detail']
    assert detail['within'] == 'calendar_week' and detail['reason'] == 'imbalance'
    assert set(detail['affected_shift_ids']) == {first, second}
    assert detail['actual'] == {preferred: 2, other: 0}
    assert evaluate(disabled(skewed, weekly['id']))['valid']
    partial = evaluate({**skewed, '_partial': {'shifts': {second}, 'people': set()}})
    assert breaches(partial, 'person_findings')
    separate = {**skewed, 'organisation': {**skewed['organisation'], 'week_start': 0}}
    assert evaluate(separate)['valid']

    first_duty = shift(skewed, first)
    restricted = {**skewed, 'shifts': [{**first_duty, 'participants': [
        p for p in first_duty['participants'] if p['person_id'] != other]}, shift(skewed, second)]}
    assert not breaches(evaluate(restricted))

    # Keep the first duty fixed and ask the solver to fill the trainee place on the second.
    second_duty = shift(skewed, second)
    second_duty['participants'] = [p for p in second_duty['participants'] if p['person_id'] != trainee]
    skewed['generation_session_ids'] = [second]
    skewed['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0,
        'scoring': {'weights': {'coverage': 0, 'rules': 0, 'fairness': 0, 'preferences': 100, 'stability': 1}}}

    def assigned_supervisor(data, sid):
        return next(p['supervisor_person_id'] for p in shift(data, sid)['participants'] if p['person_id'] == trainee)

    for seed in (11, 29, 47):
        result = solve(skewed, seed)
        assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, result
        candidate = feasible(skewed, result)
        assert (assigned_supervisor(candidate, first), assigned_supervisor(candidate, second)) == (preferred, other)
    without_weekly = disabled(skewed, weekly['id'])
    candidate = feasible(without_weekly, solve(without_weekly, 11))
    assert assigned_supervisor(candidate, second) == preferred


@pytest.mark.cpu_budget
def test_department_scale_pairing_helper_stays_bounded():
    began = time.process_time()
    for session in range(500):
        levelled_pairing([f't{session}-{i}' for i in range(5)], ['s1', 's2', 's3'])
    elapsed = time.process_time() - began
    # CI records the actual value; this generous budget catches accidental
    # rota-wide scans while remaining independent of CP-SAT search time.
    from tests.test_performance_budget import python_budget
    assert elapsed < python_budget(2)
