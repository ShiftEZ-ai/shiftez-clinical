"""Golden witness for counting worked weekends in a workload block."""
import copy

from packages.domain.finding_causes import quota_shortfalls
from packages.domain.validation import evaluate, finding_observations, prepare_assignment_trials
from tests.golden_checks import disabled, feasible, place, register_check, shift, solve


@register_check
def check_weekend_block(data, ids, spec):
    expected = spec['expect']
    person = ids[expected['validator']['scope_person']]
    open_session = ids[expected['counterfactual']['open']]
    rule = ids['workload']

    def observe(work, name):
        checked = evaluate(work)
        counts = sorted([r['starts_on'], r['ends_on'], r['actual']] for r in checked['quota_report']['rows']
                        if r['policy_id'] == rule and r['person_id'] == person)
        assert counts == expected['validator'][name], checked
        codes = {r['code'] for r in finding_observations(checked)
                 if r.get('rule_id') == rule and r['person_id'] == person}
        assert codes == ({expected['validator']['code']} if name == 'broken' else set()), checked

    broken = copy.deepcopy(data)
    place(broken, open_session, [person])
    observe(broken, 'broken')
    # With only the fixed clinician eligible, the later weekend cannot be filled while the cap binds.
    only_one = copy.deepcopy(data)
    other = ids[expected['counterfactual']['assigned_to']]
    only_one['eligibilities'] = [entry for entry in only_one['eligibilities'] if entry['person_id'] != other]
    # Two editable sessions share one weekend in the first block. The other person is ineligible.
    readiness = copy.deepcopy(only_one)
    readiness['shifts'] = [{**duty, 'participants': []} for duty in readiness['shifts'] if duty['id'] != open_session]
    policy = next(p for p in readiness['policies'] if p['id'] == rule)
    minimum = expected['readiness']['required']
    policy['definition']['rule']['lines'][0]['numbers'] = {'min': {'value': minimum, 'level': 'mandatory'}}
    shortfalls = quota_shortfalls(prepare_assignment_trials(readiness))
    observed = {(r['code'], tuple(r['person_ids']), r['starts_on'], r['ends_on'], r['required'], r['possible'])
                for r in shortfalls if rule in r['rule_ids']}
    assert observed == {
        (expected['readiness']['code'], (pid,), start, end, minimum, possible)
        for start, end, worked in expected['validator']['allowed']
        for pid, possible in ((person, worked), (other, 0))
    }, shortfalls

    off = disabled(only_one, rule)
    seeds = expected['seed_robustness']['seeds']
    for seed in seeds:
        result = solve(data, seed, feasibility_only=True)
        assert result['status'] == expected['counterfactual']['candidate'], result
        candidate = feasible(data, result)
        assert {p['person_id'] for p in shift(candidate, open_session)['participants']} == {other}
        observe(candidate, 'allowed')
        blocked = solve(only_one, seed, feasibility_only=True)
        assert blocked['status'] == expected['counterfactual']['rule_on'], blocked
        candidate = feasible(off, solve(off, seed, feasibility_only=True))
        candidate['policies'] = copy.deepcopy(data['policies'])
        observe(candidate, 'broken')
    return {'assertions': {'validator', 'counterfactual', 'readiness', 'seed_robustness'},
            'bindings': {'workload': len(seeds)}}
