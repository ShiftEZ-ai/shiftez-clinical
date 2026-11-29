"""Mandatory allocation order and required cover on both schedulers."""
import copy
from datetime import datetime, timedelta

from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import disabled, feasible, place, register_check, retime, shift, solve


@register_check
def check_mandatory_order(data, ids, spec):
    from packages.domain.generation import generate as greedy

    expected = spec['expect']
    witness = expected['validator']
    def reserve(rota):
        rota['availability'] = [row for row in rota['availability'] if row['id'] != ids['leave']]
        place(rota, ids['reserved'], [{'person_id': ids['person'], 'fixed': True}])

    def strict_order(rota):
        order = next(p for p in rota['policies'] if p['id'] == ids['order'])
        order['definition']['rule']['lines'] = order['definition']['rule']['lines'][:2]

    unqualified = disabled(data, ids['coverage'])
    strict_order(unqualified)
    no_available_earlier = copy.deepcopy(unqualified)
    del no_available_earlier['people'][ids['second']]
    with_exception = disabled(data, ids['coverage'])
    del with_exception['people'][ids['second']]
    reserve(with_exception)
    strict = copy.deepcopy(with_exception)
    strict_order(strict)

    minimum_cover = copy.deepcopy(data)
    reserve(minimum_cover)
    strict_order(minimum_cover)

    def order_findings(rota):
        return [f for f in finding_observations(evaluate(rota)) if f['code'] == witness['code']]

    assigned_later = copy.deepcopy(strict)
    early, late = ids[witness['earlier']], ids[witness['later']]
    place(assigned_later, ids['required_later'], [ids['person']])
    assert not order_findings(assigned_later)
    place(assigned_later, late, [ids['person']])
    [breach] = order_findings(assigned_later)
    assert (breach['severity'], breach['rule_id'], breach['shift_id']) == ('error', ids['order'], late)
    assert breach['detail']['earlier_shift_id'] == early
    place(assigned_later, early, [ids['person']])
    assert not order_findings(assigned_later)

    observed = {}
    seeds = expected['seed_robustness']['seeds']
    for key, rota in (('strict', strict), ('with_exception', with_exception),
                      ('no_available_earlier', no_available_earlier)):
        results = [greedy(rota, 5, deterministic=True), *(solve(rota, seed) for seed in seeds)]
        for result in results:
            feasible(rota, result)
            assigned = {row['shift_id'] for row in result['additions'] if row['participant']['person_id'] == ids['person']}
            assert assigned == {ids[name] for name in expected['counterfactual'][key]}, (key, result)
            assert ids['required_later'] in assigned and early not in assigned
            observed[key] = assigned

    cover = expected['required_cover']
    qualification = expected['unqualified_earlier']
    for engine in (lambda rota: solve(rota, seeds[0]), lambda rota: greedy(rota, 5, deterministic=True)):
        candidate = feasible(minimum_cover, engine(minimum_cover))
        assert {p['person_id'] for p in shift(candidate, ids[cover['duty']])['participants']} == {
            ids[name] for name in cover['people']}
        assert not shift(candidate, early)['participants'] and not shift(candidate, late)['participants']
        candidate = feasible(unqualified, engine(unqualified))
        assert not shift(candidate, ids[qualification['empty']])['participants']
        assert shift(candidate, ids[qualification['filled']])['participants']

    # The earlier rota is outside the editable focus but keeps its existing late assignment.
    boundary = copy.deepcopy(strict)
    place(boundary, late, [ids['person']])
    focus = ids['other_week']
    saturday = datetime.fromisoformat(shift(boundary, early)['start']) + timedelta(days=5)
    retime(boundary, focus, saturday.isoformat())
    boundary['focus_ids'] = [focus]
    assert not order_findings(boundary)
    result = solve(boundary, seeds[0])
    feasible(boundary, result)
    assert result['additions'] == result['removals'] == []
    return {'assertions': {'validator', 'counterfactual', 'required_cover', 'unqualified_earlier', 'seed_robustness'},
            'bindings': {'order': len(observed['with_exception'] - observed['strict'])}}
