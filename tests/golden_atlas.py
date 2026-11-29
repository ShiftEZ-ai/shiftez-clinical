"""Independent witnesses for rolling Fair share and session-local supervision."""
from collections import Counter
from copy import deepcopy

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import SpreadEvenly
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import disabled, feasible, place, register_check, shift, solve
from tests.golden_safety import policy


@register_check
def check_fair_share(data, ids, spec):
    expected = spec['expect']
    rule_id = ids['share']
    people = {ids[name]: name for name in expected['people']}

    def assert_comparison(snapshot, key):
        goals = [row for row in evaluate(snapshot).get('goals', [])
                 if row['policy_id'] == rule_id and row['metric'] == 'duties']
        separate_groups = key in ('within_group', 'within_group_day_window')
        actual = sorted((row['line_id'] if separate_groups else None,
                         row['period_start'], row['period_end'],
                         sorted((people[p['person_id']], p['planned'], p['expected']) for p in row['people']))
                        for row in goals)
        assert actual == sorted((row.get('line_id'), row['start'], row['end'],
                                 [tuple(person) for person in row['rows']]) for row in expected[key])

    def variant(**updates):
        result = deepcopy(data)
        for line in policy(result, rule_id)['definition']['rule']['lines']:
            goal = line['settings']['balance_goal']
            if goal['metric'] == 'duties':
                goal.update(updates)
        return result

    assert_comparison(data, 'pooled')
    separate = variant(comparison='within_group')
    assert_comparison(separate, 'within_group')
    day_window = {'period_months': None, 'period_days': 32}
    assert_comparison(variant(**day_window), 'day_window')
    assert_comparison(variant(comparison='within_group', **day_window), 'within_group_day_window')

    changed_choices = 0
    for seed in expected['seed_robustness']['seeds']:
        assigned = []
        for snapshot, key in ((data, 'pooled'), (separate, 'within_group')):
            candidate = feasible(snapshot, solve(snapshot, seed))
            [assignment] = shift(candidate, ids['choice'])['participants']
            person = people[assignment['person_id']]
            assert person == expected['solver_choice'][key]
            assigned.append(person)
        changed_choices += assigned[0] != assigned[1]
    return {'assertions': {'pooled', 'within_group', 'day_window', 'within_group_day_window',
                           'solver_choice', 'seed_robustness'},
            'bindings': {'share': changed_choices}}


@register_check
def check_spread(data, ids, spec):
    expected = spec['expect']
    observed = expected['session_loads']
    supervisors = [ids[name] for name in observed['supervisors']]
    trainees = [ids[name] for name in observed['trainees']]
    duties = [ids[name] for name in observed['duties']]
    rule_id = ids['spread']
    first_places = disabled(data, rule_id)
    data = disabled(data, ids['order'])
    rule = policy(data, rule_id)['definition']['rule']
    assert (rule['holder'], rule['within'], rule['mode'], rule['maximum_gap']) == (
        observed['holder'], observed['within'], observed['mode'], observed['maximum_gap'])

    def loads(snapshot, duty_id):
        participants = shift(snapshot, duty_id)['participants']
        assert {p['person_id'] for p in participants if p['participation'] == 'supervisor'} == set(supervisors)
        members = [p for p in participants if p['participation'] == 'trainee']
        assert {p['person_id'] for p in members} == set(trainees)
        assigned = Counter(p['supervisor_person_id'] for p in members)
        assert assigned.keys() <= set(supervisors)
        return sorted(assigned[pid] for pid in supervisors)

    broken = deepcopy(data)
    for duty_id, supervisor in zip(duties, supervisors, strict=True):
        place(broken, duty_id, [{'person_id': pid, 'participation': 'supervisor'} for pid in supervisors] +
              [{'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': supervisor} for pid in trainees])
        assert loads(broken, duty_id) == observed['skewed']
    def imbalances(snapshot):
        return {(f['shift_id'], f['code'], f['detail']['reason'])
                for f in finding_observations(evaluate(snapshot))
                if f.get('rule_id') == rule_id and f['severity'] == 'error'}

    findings = imbalances(broken)
    assert findings == {(duty_id, observed['code'], 'imbalance') for duty_id in duties}
    rule_off = disabled(broken, rule_id)
    assert evaluate(rule_off)['valid']

    allowed_gap = expected['permitted_gap']
    with pytest.raises(ValidationError, match='Levelled spread uses a maximum gap'):
        SpreadEvenly.model_validate({**rule, 'maximum_gap': allowed_gap})
    maximum_gap = deepcopy(broken)
    settings = policy(maximum_gap, rule_id)['definition']
    settings['rule'] = SpreadEvenly.model_validate({
        **rule, 'mode': 'maximum_gap', 'maximum_gap': allowed_gap}).model_dump(mode='json')
    assert evaluate(maximum_gap)['valid']
    settings['rule']['maximum_gap'] = allowed_gap - 1
    assert imbalances(maximum_gap) == findings

    for seed in expected['seed_robustness']['seeds']:
        draft = feasible(data, solve(data, seed))
        assert all(loads(draft, duty_id) == observed['levelled'] for duty_id in duties)
        on = feasible(broken, solve(broken, seed))
        off = feasible(rule_off, solve(rule_off, seed))
        for duty_id, supervisor in zip(duties, supervisors, strict=True):
            assert loads(on, duty_id) == observed['levelled']
            assert loads(off, duty_id) == observed['skewed']
            assert {p['supervisor_person_id'] for p in shift(off, duty_id)['participants']
                    if p['participation'] == 'trainee'} == {supervisor}
    from packages.domain.generation import generate as greedy
    for duty_id in duties:
        place(first_places, duty_id, [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}
                                      for pid in supervisors])
    without_order = disabled(first_places, ids['order'])
    order = expected['first_trainee_places']
    bound = set()
    for mode in ('weighted', 'tiered'):
        for variant, original in (('with_order', first_places), ('without_order', without_order)):
            trial = {**original, 'generation_options': {**original['generation_options'], 'allocation_order': mode}}
            results = [greedy(trial, 5, deterministic=True),
                       *(solve(trial, seed) for seed in expected['seed_robustness']['seeds'])]
            for result in results:
                candidate = feasible(trial, result)
                for duty_id in duties:
                    assert loads(candidate, duty_id) == order[variant], (mode, variant, result)
                    if variant == 'with_order':
                        bound.add(duty_id)
    return {'assertions': {'session_loads', 'permitted_gap', 'seed_robustness', 'first_trainee_places'},
            'bindings': {'spread': len({duty_id for duty_id, _, _ in findings}), 'order': len(bound)}}
