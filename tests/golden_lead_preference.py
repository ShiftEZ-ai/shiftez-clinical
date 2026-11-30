"""Golden witnesses for the advisory score of qualified team leads."""
import copy

from packages.domain.allocation_score import SCALE, allocation_score_items
from packages.domain.conditions import active_rules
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

    reversed_preference = copy.deepcopy(data)
    policy = next(p for p in reversed_preference['policies'] if p['id'] == ids['pref'])
    policy['definition']['rule']['lines'][0]['who']['conditions'][0]['values'] = [alternate]
    fallback = copy.deepcopy(data)
    rule = next(p for p in fallback['policies'] if p['id'] == ids['lead'])
    rule['definition']['rule']['lines'][0]['who']['conditions'][0]['values'] = [alternate]
    bindings = 0
    for seed in spec['expect']['seed_robustness']['seeds']:
        assert leader(feasible(data, solve(data, seed))) == preferred
        assert leader(feasible(reversed_preference, solve(reversed_preference, seed))) == alternate
        assert leader(feasible(fallback, solve(fallback, seed))) == alternate
        bindings += 1
    chosen = feasible(data, greedy(data, 5))
    assert leader(chosen) == preferred
    assert leader(feasible(reversed_preference, greedy(reversed_preference, 5))) == alternate
    assert leader(feasible(fallback, greedy(fallback, 5))) == alternate

    def lead_item(draft):
        policies = active_rules(draft['policies'], context=draft)
        [item] = [item for item in allocation_score_items({**draft, 'policies': policies})
                  if item['label'] == score_item['label']]
        assert item['weight'] == score_item['weight'] and item['active']
        return item['person_id'], item['loss']

    assert lead_item(chosen) == (preferred, 0)
    missed = copy.deepcopy(chosen)
    for person in shift(missed, sid)['participants']:
        person['team_lead'] = person['person_id'] == alternate
    assert lead_item(missed) == (alternate, SCALE)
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
    return {'assertions': {'preferred_lead', 'seed_robustness', 'score_item', 'mixed_levels', 'concurrent_lead'},
            'bindings': {'pref': bindings}}
