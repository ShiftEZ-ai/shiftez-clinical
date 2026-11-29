"""The allocation order witness across both scheduler modes."""
import copy

from packages.domain.validation import evaluate
from tests.golden_checks import disabled, feasible, place, register_check, shift, solve


@register_check
def check_allocation_order(data, ids, spec):
    from packages.domain.generation import generate as greedy
    from packages.domain.score import schedule_score

    expected = spec['expect']
    invariance = expected['invariance']
    sid = ids['duty']
    gapped = disabled(data, ids['middle'])
    dense = copy.deepcopy(gapped)
    dense_places = {ids[key]: rank for key, rank in invariance['dense_places'].items()}
    for policy in dense['policies']:
        if policy['id'] in dense_places:
            policy['definition']['rule']['session_priority'] = dense_places[policy['id']]
    counterfactual = disabled(gapped, ids['first'])
    with_order = ids[invariance['with_order']]
    without_first = ids[expected['counterfactual']['without_first']]

    def preference(rota, pid):
        trial = copy.deepcopy(rota)
        place(trial, sid, [pid])
        return schedule_score(trial, evaluate(trial))['components']['preferences']['value']

    for pid in (with_order, without_first):
        assert preference(data, pid) == preference(gapped, pid) == preference(dense, pid)
    assert preference(gapped, without_first) > preference(gapped, with_order)

    bindings = 0
    for mode in ('weighted', 'tiered'):
        for rota, person in ((data, with_order), (gapped, with_order),
                             (dense, with_order), (counterfactual, without_first)):
            trial = {**rota, 'generation_options': {**rota['generation_options'], 'allocation_order': mode}}
            results = [greedy(trial, 5, deterministic=True),
                       *(solve(trial, seed) for seed in expected['seed_robustness']['seeds'])]
            for result in results:
                candidate = feasible(trial, result)
                assert [p['person_id'] for p in shift(candidate, sid)['participants']] == [person], (mode, result)
                if person == without_first:
                    bindings += 1
    return {'assertions': {'invariance', 'counterfactual', 'seed_robustness'}, 'bindings': {'first': bindings}}
