"""A mandatory zero ceiling takes effect without refreshing a draft."""
from copy import deepcopy

from packages.domain.generation import _generate as greedy_generate
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import feasible, place, register_check, shift, solve


@register_check
def check_live_zero_limits(data, ids, spec):
    expected = spec['expect']
    session, person = ids['session'], ids['limited']
    rule_ids = {ids[key] for key in expected['binding_rules']}
    live_rules = {row['id']: row for row in data['policies'] if row['id'] in rule_ids}
    assert live_rules.keys() == rule_ids
    assert all(row.get('_live_zero') for row in live_rules.values())

    assert data['focus_ids'] == [session] and not shift(data, session)['participants']
    # The only eligible candidate in the check could fill the session without the tested rule.
    control = {**data, 'planning_population': {session: [person]},
               'policies': [row for row in data['policies'] if row['id'] not in rule_ids]}

    bindings = {}
    for key in expected['binding_rules']:
        rid = ids[key]
        capped = {**control, 'policies': [*control['policies'], live_rules[rid]]}
        forced = deepcopy(capped)
        place(forced, session, [person])
        findings = [row for row in finding_observations(evaluate(forced)) if row.get('rule_id') == rid]
        assert [(row['code'], row['person_id'], row['severity']) for row in findings] == [
            (expected[key], person, 'error')]
        bindings[key] = len(findings)

        def check_engine(generate, blocked_status):
            filled = feasible(control, generate(deepcopy(control)))
            assert [row['person_id'] for row in shift(filled, session)['participants']] == [person]
            result = generate(deepcopy(capped))
            assert result['status'] == blocked_status and not result['additions'], (key, result)

        # Exercise greedy before its CP-SAT repair step.
        check_engine(lambda snapshot: greedy_generate(snapshot, 5), expected['greedy_status'])
        for seed in expected['seed_robustness']['seeds']:
            check_engine(lambda snapshot: solve(snapshot, seed, feasibility_only=True), expected['cp_sat_status'])

    return {'assertions': {*expected['binding_rules'], 'greedy_status', 'cp_sat_status', 'seed_robustness'},
            'bindings': bindings}


@register_check
def check_captured_mixed_zero_ceiling(data, ids, spec):
    expected = spec['expect']
    session = ids['session']
    binding_ids = {ids[key] for key in expected['binding_rules']}
    seeds = expected['seed_robustness']['seeds']
    bindings = {}
    for key in expected['binding_rules']:
        witness = expected[key]
        person = ids[witness['person']]
        placed = deepcopy(data)
        place(placed, session, [person])
        findings = [row for row in finding_observations(evaluate(placed))
                    if row.get('rule_id') in binding_ids]
        finding, = findings
        assert (finding['code'], finding['person_id'], finding['severity'], finding['rule_id']) == (
            witness['code'], person, 'error', ids[key])
        if 'maximum' in witness:
            assert finding['detail']['maximum'] == witness['maximum']
        bindings[key] = len(findings)

        capped = {**data, 'planning_population': {session: [person]}}
        control = {**capped, 'policies': [row for row in capped['policies'] if row['id'] not in binding_ids]}
        filled = feasible(control, solve(control, seeds[0]))
        assert [row['person_id'] for row in shift(filled, session)['participants']] == [person]
        for seed in seeds:
            blocked = solve(capped, seed, feasibility_only=True)
            assert blocked['status'] == expected['cp_sat_status'] and not blocked['additions']

    return {'assertions': {*bindings, 'seed_robustness'}, 'bindings': bindings}
