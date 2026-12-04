"""Golden witnesses for the advisory score of qualified team leads."""
import copy
from datetime import timedelta

from packages.domain.allocation_score import SCALE, allocation_score_items
from packages.domain.conditions import active_rules
from packages.domain.generation import _generate, generate as greedy
from packages.domain.rule_lines import expand
from packages.domain.score import schedule_score
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.golden_checks import feasible, place, register_check, shift, solve
from tests.scheduler_departments import _id


def partial_presence(duty):
    start = aware(duty['start'])
    return [{'start': duty['start'], 'end': (start + timedelta(hours=1)).isoformat()},
            {'start': (start + timedelta(hours=2)).isoformat(), 'end': duty['end']}]


def check_required_lead_order(data, ids, spec):
    expected = spec['expect']['required_lead_order']
    first, fallback = ids[expected['first']], ids[expected['fallback']]
    sid = ids['duty']
    ordered = copy.deepcopy(data)
    policy = next(p for p in ordered['policies'] if p['id'] == ids['lead'])
    [line] = policy['definition']['rule']['lines']
    groups = line['settings']['team_lead_requirement']['selection_order']
    assert [group['conditions'][0]['values'] for group in groups] == [[first], [first, fallback]]

    def lead_on(snapshot):
        return [p['person_id'] for p in shift(snapshot, sid)['participants'] if p.get('team_lead')]

    def check_engines(snapshot, chosen):
        for proposal in (_generate(snapshot, 5), solve(snapshot, 11)):
            assert lead_on(feasible(snapshot, proposal)) == [chosen]

    def lead_errors(snapshot):
        return {f['code'] for f in evaluate(snapshot)['findings']
                if f['rule_id'] == policy['id'] and f['severity'] == 'error'}

    wrong = copy.deepcopy(ordered)
    place(wrong, sid, [first, {'person_id': fallback, 'team_lead': True}])
    ordered_errors = lead_errors(wrong)
    assert ordered_errors == {'LEAD_NOT_QUALIFIED', 'LEAD_GAP'}

    rebalance = copy.deepcopy(wrong)
    rebalance['generation_options']['mode'] = 'rebalance'
    repaired = _generate(rebalance, 5)
    assert any(row['person_id'] == fallback and row['reason'] == 'Changed team lead'
               for row in repaired['removals'])
    assert lead_on(feasible(rebalance, repaired)) == [first]

    [wrong_line] = next(p for p in wrong['policies'] if p['id'] == policy['id'])['definition']['rule']['lines']
    wrong_line['settings']['team_lead_requirement'].pop('selection_order')
    unordered_errors = lead_errors(wrong)
    assert not unordered_errors
    check_engines(ordered, first)

    after_capture = copy.deepcopy(ordered)
    rank = ids['rank']
    live_rank = {**after_capture['categories'][rank], 'ends_on': shift(after_capture, sid)['start'][:10]}
    after_capture['_current_safety_scope_inputs'] = {'categories': {**after_capture['categories'], rank: live_rank}}
    live_policy = next(p for p in after_capture['policies'] if p['id'] == policy['id'])
    live_policy['_current_safety_scope'] = True
    [live_line] = live_policy['definition']['rule']['lines']
    live_line['settings']['team_lead_requirement']['selection_order'] = [
        {'conditions': [{'field': 'category_ids', 'values': [rank]}, {'field': 'person_ids', 'values': [first]}]},
        {'conditions': [{'field': 'person_ids', 'values': [fallback]}]},
    ]
    live_lead = ids[spec['expect']['live_rank_lead']]
    check_engines(after_capture, live_lead)
    place(after_capture, sid, [{'person_id': first, 'team_lead': True}, fallback])
    assert lead_errors(after_capture) == ordered_errors

    only_fallback = copy.deepcopy(ordered)
    duty = shift(only_fallback, sid)
    for definition in (duty['type_snapshot']['definition'], only_fallback['types'][ids['type']]['definition']):
        definition['requirements'][0].update(minimum=1, maximum=1)
    place(only_fallback, sid, [fallback])
    check_engines(only_fallback, fallback)

    whole = copy.deepcopy(ordered)
    whole_duty = shift(whole, sid)
    for definition in (whole_duty['type_snapshot']['definition'], whole['types'][ids['type']]['definition']):
        definition['requirements'][0].update(minimum=1, maximum=2)
    [whole_line] = next(p for p in whole['policies'] if p['id'] == policy['id'])['definition']['rule']['lines']
    whole_line['settings']['team_lead_requirement']['continuity'] = 'whole_duty'
    partial = {'person_id': first, 'segments': partial_presence(whole_duty)}
    place(whole, sid, [{**partial, 'team_lead': True}, fallback])
    assert lead_errors(whole) == {'LEAD_NOT_QUALIFIED', 'LEAD_GAP'}
    place(whole, sid, [partial, fallback])
    check_engines(whole, fallback)

    no_eligible = copy.deepcopy(only_fallback)
    [row] = next(p for p in no_eligible['policies'] if p['id'] == policy['id'])['definition']['rule']['lines']
    row['settings']['team_lead_requirement']['selection_order'].pop()
    place(no_eligible, sid, [{'person_id': fallback, 'fixed': True}])

    # The first group still wins when its only member is protected from lead edits.
    protected = copy.deepcopy(ordered)
    place(protected, sid, [{'person_id': first, 'fixed': True}, fallback])
    for snapshot in (no_eligible, protected):
        proposal = _generate(snapshot, 5)
        assert not [p for p in proposal['additions'] if p['participant'].get('team_lead')]
        for validation in (evaluate(snapshot), proposal['validation']):
            assert any(f['code'] == 'LEAD_GAP' and f['severity'] == 'error' and f['detail'].get('required') == 1
                       for f in validation['findings'])
        solved = solve(snapshot, 11)
        assert solved['status'] in {'requirements_conflict', 'candidate_with_gaps'}, solved
    return len(ordered_errors - unordered_errors)


@register_check
def check_lead_preference(data, ids, spec):
    lead_bindings = check_required_lead_order(data, ids, spec)
    data = copy.deepcopy(data)
    lead = next(p for p in data['policies'] if p['id'] == ids['lead'])
    lead['definition']['rule']['lines'][0]['settings']['team_lead_requirement'].pop('selection_order')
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
    line['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    shared_preference = next(p for p in shared['policies'] if p['id'] == ids['pref'])
    shared_preference['definition']['rule']['lines'][0]['where']['conditions'][0]['values'] = [second_type]
    candidate = feasible(shared, solve(shared, spec['expect']['seed_robustness']['seeds'][0]))
    assert [p['person_id'] for duty in candidate['shifts'] for p in duty['participants'] if p.get('team_lead')] == [
        ids[spec['expect']['concurrent_lead']]]
    assert_margin(candidate, second['id'], sid, alternate)

    # The concurrent line is continuous, but its candidate pool must also obey
    # the whole-duty line on the first duty. A higher-tier attendee with a break
    # cannot disqualify the fallback during the parts where both are present.
    ordered_first = ids[spec['expect']['required_lead_order']['first']]
    ordered_fallback = ids[spec['expect']['required_lead_order']['fallback']]
    line['settings']['team_lead_requirement'].update(continuity='continuous', selection_order=[
        {'conditions': [{'field': 'person_ids', 'values': [pid]}]} for pid in (ordered_first, ordered_fallback)])
    whole_line = copy.deepcopy(line)
    whole_line.update(id=_id('golden-lead-preference', 'whole-duty-line'),
        numbers={'max': {'value': 1, 'level': 'mandatory'}},
        settings={'team_lead_requirement': {'continuity': 'whole_duty'}})
    whole_line['where']['conditions'][0]['values'] = [first['assignment_type_id']]
    shared_lead['definition']['rule']['lines'].append(whole_line)
    shared['types'][second_type]['definition'] = copy.deepcopy(shared['types'][second_type]['definition'])
    for definition in (first['type_snapshot']['definition'], shared['types'][ids['type']]['definition']):
        definition['requirements'][0].update(minimum=1, maximum=2)
    for definition in (second['type_snapshot']['definition'], shared['types'][second_type]['definition']):
        definition['requirements'][0].update(minimum=0, maximum=1)
    place(shared, second['id'], [])
    partial = {'person_id': ordered_first, 'segments': partial_presence(first)}
    place(shared, sid, [partial, {'person_id': ordered_fallback, 'team_lead': True}])
    assert evaluate(shared)['valid']
    place(shared, sid, [partial, ordered_fallback])
    candidate = feasible(shared, solve(shared, 11))
    assert [(duty['id'], p['person_id']) for duty in candidate['shifts']
            for p in duty['participants'] if p.get('team_lead')] == [(sid, ordered_fallback)]
    return {'assertions': {'preferred_lead', 'seed_robustness', 'score_item', 'mixed_levels', 'concurrent_lead',
                           'score_margin', 'required_lead_order', 'live_rank_lead'},
            'bindings': {'pref': bindings, 'lead': lead_bindings}}
