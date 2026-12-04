"""The allocation order witness across both scheduler modes."""
import copy

from packages.domain.validation import evaluate
from tests.golden_checks import disabled, feasible, place, register_check, shift, solve


@register_check
def check_supervisor_preference(data, ids, spec):
    from packages.domain.allocation_score import allocation_score_items
    from packages.domain.conditions import active_rules
    from packages.domain.generation import generate as basic
    from packages.domain.score_normalization import SCORE_SCALE

    expected = spec['expect']
    pairs = {ids[duty]: ids[supervisor] for duty, supervisor in expected['role_transfer'].items()}
    supervisors = set(pairs.values())
    trainee = ids['trainee']
    seeded = copy.deepcopy(data)
    for sid in pairs:
        place(seeded, sid, [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}
                            for pid in sorted(supervisors)])

    def pairing(rota, sid):
        return next(row for row in shift(rota, sid)['participants'] if row['person_id'] == trainee)

    def loss(rota):
        assert evaluate(rota)['valid']
        items = allocation_score_items({**rota, 'policies': active_rules(rota)})
        [row] = [item for item in items if item['person_id'] == trainee
                 and item['label'] == 'missed positive allocation priority']
        return row['loss']

    results = [basic(seeded, 5, deterministic=True),
               *(solve(seeded, seed) for seed in expected['seed_robustness']['seeds'])]
    for result in results:
        candidate = feasible(seeded, result)
        assert {sid: pairing(candidate, sid)['supervisor_person_id'] for sid in pairs} == pairs
        assert loss(candidate) == SCORE_SCALE * expected['recorded_pair']['preferred_loss']
        wrong = copy.deepcopy(candidate)
        for sid, supervisor in pairs.items():
            [other] = supervisors - {supervisor}
            pairing(wrong, sid)['supervisor_person_id'] = other
        assert loss(wrong) == SCORE_SCALE * expected['recorded_pair']['other_loss']

    return {'assertions': {'role_transfer', 'recorded_pair', 'seed_robustness'},
            'bindings': {'preference': len(pairs)}}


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
