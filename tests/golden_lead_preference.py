"""Golden witnesses for the advisory score of qualified team leads."""
import copy
from datetime import timedelta

from packages.domain.allocation_score import SCALE, allocation_score_items
from packages.domain.conditions import active_rules
from packages.domain.fairness import local_day
from packages.domain.generation import generate as greedy
from packages.domain.rule_lines import expand
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate
from tests.golden_checks import feasible, place, register_check, shift, solve
from tests.scheduler_departments import _id


@register_check
def check_lead_preference(data, ids, spec):
    expected = spec['expect']['preferred_lead']
    preferred, alternate = ids[expected['preferred']], ids[expected['alternate']]
    sid = ids['duty']
    score_item = spec['expect']['score_item']
    preference = next(p for p in data['policies'] if p['id'] == ids['pref'])
    copies = {p['template_line']['slot']: p['definition'] for p in expand(preference)}
    assert {slot: definition['strength'] for slot, definition in copies.items()} == spec['expect']['mixed_levels']
    assert copies['priority']['rule'].get('lead_priority', 0) == 0
    assert copies['lead_priority']['rule']['priority'] == 0

    def leader(draft):
        people = shift(draft, sid)['participants']
        assert {p['person_id'] for p in people} == {preferred, alternate}
        [lead] = [p['person_id'] for p in people if p.get('team_lead')]
        return lead

    def scored(draft):
        validation = evaluate(draft)
        assert validation['valid'], validation
        return schedule_score(draft, validation)

    def assert_margin(draft, selected_duty, other_duty, other_person):
        alternative = copy.deepcopy(draft)
        for duty_id in {selected_duty, other_duty}:
            for person in shift(alternative, duty_id)['participants']:
                person['team_lead'] = (duty_id, person['person_id']) == (other_duty, other_person)
        better = scored(draft)['components']['preferences']['value']
        worse = scored(alternative)['components']['preferences']['value']
        assert better - worse >= spec['expect']['score_margin'], (better, worse)

    reversed_preference = copy.deepcopy(data)
    policy = next(p for p in reversed_preference['policies'] if p['id'] == ids['pref'])
    policy['definition']['rule']['lines'][0]['who']['conditions'][0]['values'] = [alternate]
    fallback = copy.deepcopy(data)
    rule = next(p for p in fallback['policies'] if p['id'] == ids['lead'])
    rule['definition']['rule']['lines'][0]['who']['conditions'][0]['values'] = [alternate]
    bindings = 0
    for seed in spec['expect']['seed_robustness']['seeds']:
        selected = feasible(data, solve(data, seed))
        assert leader(selected) == preferred
        assert_margin(selected, sid, sid, alternate)
        reversed_selected = feasible(reversed_preference, solve(reversed_preference, seed))
        assert leader(reversed_selected) == alternate
        assert_margin(reversed_selected, sid, sid, preferred)
        assert leader(feasible(fallback, solve(fallback, seed))) == alternate
        bindings += 1
    chosen = feasible(data, greedy(data, 5))
    assert leader(chosen) == preferred
    assert leader(feasible(reversed_preference, greedy(reversed_preference, 5))) == alternate
    assert leader(feasible(fallback, greedy(fallback, 5))) == alternate

    def lead_items(draft):
        policies = active_rules(draft['policies'], context=draft)
        items = [item for item in allocation_score_items({**draft, 'policies': policies})
                 if item['label'] == score_item['label']]
        assert all(item['weight'] == score_item['weight'] and item['active'] for item in items)
        return {item['person_id']: item['loss'] for item in items}

    assert lead_items(chosen) == {preferred: 0}
    missed = copy.deepcopy(chosen)
    for person in shift(missed, sid)['participants']:
        person['team_lead'] = person['person_id'] == alternate
    assert lead_items(missed) == {alternate: SCALE, preferred: SCALE}
    assert any(score_item['label'] in item['text'] and item['component'] == 'preferences'
               for item in schedule_score(missed, evaluate(missed))['why'])

    shared = copy.deepcopy(data)
    first = shift(shared, sid)
    for definition in (first['type_snapshot']['definition'], shared['types'][first['assignment_type_id']]['definition']):
        definition['requirements'][0].update(minimum=1, maximum=1)
    second_type = _id('golden-lead-preference', 'concurrent-type')
    shared['types'][second_type] = {**shared['types'][first['assignment_type_id']], 'id': second_type}
    second = {**copy.deepcopy(first), 'id': _id('golden-lead-preference', 'concurrent-duty'),
              'assignment_type_id': second_type}
    shared['shifts'].append(second)
    shared['focus_ids'] = [*shared['focus_ids'], second['id']]
    place(shared, sid, [alternate])
    place(shared, second['id'], [preferred])
    shared_lead = next(p for p in shared['policies'] if p['id'] == ids['lead'])
    line = shared_lead['definition']['rule']['lines'][0]
    line['where']['conditions'][0]['values'].append(second_type)
    line['settings'] = {'team_lead_requirement': {'count_scope': 'concurrent_duties'}}
    shared_preference = next(p for p in shared['policies'] if p['id'] == ids['pref'])
    shared_preference['definition']['rule']['lines'][0]['where']['conditions'][0]['values'] = [second_type]
    candidate = feasible(shared, solve(shared, spec['expect']['seed_robustness']['seeds'][0]))
    assert [p['person_id'] for duty in candidate['shifts'] for p in duty['participants'] if p.get('team_lead')] == [
        ids[spec['expect']['concurrent_lead']]]
    assert_margin(candidate, second['id'], sid, alternate)
    return {'assertions': {'preferred_lead', 'seed_robustness', 'score_item', 'mixed_levels', 'concurrent_lead', 'score_margin'},
            'bindings': {'pref': bindings}}


@register_check
def check_least_used_lead(data, ids, spec):
    from packages.domain.validation import finding_observations
    from tests.test_engine_fairness_review import policy

    expected = spec['expect']
    first, second = ids['first'], ids['second']

    def lead(draft, duty):
        [chosen] = [p['person_id'] for p in shift(draft, duty)['participants'] if p.get('team_lead')]
        return chosen

    [report] = [row for row in evaluate(data)['goals']
                if row['policy_id'] == ids['share'] and row['aim'] == 'least_used_lead']
    assert {p['person_id']: p['prior'] for p in report['people']} == {
        ids[pid]: value for pid, value in expected['prior_turns'].items()}

    # A strong first-duty target makes the ordinary fair-share choice observable.
    preferred_by_score = ids[expected['weighted_control']]
    first_day = local_day(shift(data, first)['start'], data['organisation']['timezone'])
    pressure = policy({'metric': 'lead_turns', 'period': 'custom', 'aim': 'target', 'amount': 1,
                       'starts_on': first_day, 'ends_on': first_day + timedelta(days=1),
                       'weight': 100, 'tolerance_units': 0, 'tolerance_percent': 0},
                      {'person_ids': [preferred_by_score]})
    pressure.update(id=_id('golden-lead-rotation', 'weighted-turn-target'),
                    department_id=data['workspace']['department_id'])
    pressure['definition']['strength'] = 'critical'
    data = {**data, 'policies': [*data['policies'], pressure]}
    ordinary = copy.deepcopy(data)
    share = next(p for p in ordinary['policies'] if p['id'] == ids['share'])
    for line in share['definition']['rule']['lines']:
        goal = line.get('settings', {}).get('balance_goal', {})
        if goal.get('aim') == 'least_used_lead':
            goal['aim'] = 'equal_share'

    fallback = copy.deepcopy(data)
    absent = {ids[key] for key in expected['earlier_turns']}
    fallback['eligibilities'] = [row for row in fallback['eligibilities'] if row['person_id'] not in absent]
    for duty in (first, second):
        participants = shift(fallback, duty)['participants']
        participants[:] = [p for p in participants if p['person_id'] not in absent]
    cycle = {**data, 'fairness_history': {}}
    protected = copy.deepcopy(data)
    chosen = next(p for p in shift(protected, first)['participants'] if p['person_id'] == ids[expected['protected_lead']])
    chosen.update(team_lead=True, fixed=True)
    seeds = expected['seed_robustness']['seeds']
    for seed in seeds[1:]:
        selected = feasible(data, solve(data, seed))
        assert lead(selected, first) == ids[expected['first_group']]
    for run in (lambda draft: solve(draft, seeds[0]), lambda draft: greedy(draft, 5)):
        assert lead(feasible(ordinary, run(ordinary)), first) == preferred_by_score
        solved = feasible(data, run(data))
        assert lead(solved, first) == ids[expected['first_group']]
        assert lead(feasible(fallback, run(fallback)), first) == ids[expected['fallback_group']]
        rotated = feasible(cycle, run(cycle))
        assert {lead(rotated, duty) for duty in (first, second)} == {ids[key] for key in expected['earlier_turns']}
        assert lead(feasible(protected, run(protected)), first) == ids[expected['protected_lead']]
        saved = copy.deepcopy(solved)
        for p in shift(saved, first)['participants']:
            p['team_lead'] = p['person_id'] == ids[expected['protected_lead']]
        validation = evaluate(saved)
        assert validation['valid']
        [warning] = [f for f in finding_observations(validation)
                     if f['code'] == expected['saved_warning'] and f['shift_id'] == first]
        assert warning['severity'] == 'warning' and warning['person_id'] == ids[expected['protected_lead']]
        assert warning['detail']['lead_turns'] == 1 and warning['detail']['fewest_turns'] == 0
        assert not any(f['code'] == expected['saved_warning'] for f in finding_observations(evaluate(solved)))
        items = allocation_score_items({**saved, 'policies': active_rules(saved['policies'], context=saved)})
        assert any(item['label'] == 'lead with fewer turns' and item['loss'] == SCALE for item in items)
    assertions = {'first_group', 'fallback_group', 'earlier_turns', 'protected_lead', 'saved_warning',
                  'prior_turns', 'weighted_control', 'seed_robustness'}
    return {'assertions': assertions, 'bindings': {'share': len(seeds) + 1}}
