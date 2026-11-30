"""Mandatory allocation order and required cover on both schedulers."""
import copy
from datetime import datetime, timedelta

from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import disabled, feasible, place, register_check, retime, shift, solve
from tests.scheduler_departments import apply


@register_check
def check_mandatory_order(data, ids, spec):
    from packages.domain.generation import generate as greedy, keep_assignment

    expected = spec['expect']
    witness = expected['validator']
    def reserve(rota):
        rota['availability'] = [row for row in rota['availability'] if row['id'] != ids['leave']]
        place(rota, ids['reserved'], [{'person_id': ids['person'], 'fixed': True}])

    def strict_order(rota):
        order = next(p for p in rota['policies'] if p['id'] == ids['order'])
        order['definition']['rule']['lines'] = order['definition']['rule']['lines'][:2]

    fixed_cover = expected['fixed_cover']
    overlap = expected['overlapping_cover']
    overlap_ids = {ids[overlap['earlier']], ids[overlap['later']]}
    overlapping_cover = disabled(disabled(data, ids['coverage']), ids['skill_cover'])
    overlapping_cover['shifts'] = [s for s in overlapping_cover['shifts'] if s['id'] in overlap_ids]
    overlapping_cover['focus_ids'] = [sid for sid in overlapping_cover['focus_ids'] if sid in overlap_ids]
    overlapping_cover['availability'] = [r for r in overlapping_cover['availability'] if r['id'] != ids['leave']]
    strict_order(overlapping_cover)
    # One incumbent already covers both pools. The later place tests whether that completes the earlier rank.
    place(overlapping_cover, ids[overlap['earlier']], [{'person_id': ids[overlap['qualified']], 'fixed': True}])

    data = disabled(data, ids['broad_cover'])
    data['shifts'] = [s for s in data['shifts'] if s['id'] != ids[overlap['earlier']]]
    data['focus_ids'] = [sid for sid in data['focus_ids'] if sid != ids[overlap['earlier']]]
    fixed_duty = ids[fixed_cover['duty']]
    kept = disabled(data, ids['coverage'])
    reserve(kept)
    strict_order(kept)
    place(kept, fixed_duty, [{'person_id': ids[fixed_cover['fixed']], 'fixed': True}])
    run_kept = copy.deepcopy(kept)
    incumbent = ids[fixed_cover['fixed']]
    place(run_kept, fixed_duty, [incumbent])
    kept_duty = shift(run_kept, fixed_duty)
    assert not kept_duty['locked'] and not keep_assignment(run_kept, kept_duty, kept_duty['participants'][0])
    run_kept['generation_options']['mode'] = 'fill_gaps'
    data = disabled(data, ids['skill_cover'])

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

    optional = copy.deepcopy(kept)
    place(optional, fixed_duty, [{'person_id': ids[fixed_cover['added']], 'fixed': True}, ids[fixed_cover['fixed']]])
    assert [f['shift_id'] for f in order_findings(optional)] == [fixed_duty]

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
        result = engine(kept)
        assert 'required_cover_repair' not in result
        candidate = feasible(kept, result)
        assert {p['person_id'] for p in shift(candidate, fixed_duty)['participants']} == {
            ids[fixed_cover['fixed']], ids[fixed_cover['added']]}
        assert not shift(candidate, early)['participants'] and not shift(candidate, late)['participants']
        result = engine(run_kept)
        assert 'required_cover_repair' not in result, result
        assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
        assert not result['removals']
        candidate = apply(run_kept, result)
        assert {p['person_id'] for p in shift(candidate, fixed_duty)['participants']} == {
            incumbent, ids[fixed_cover['added']]}
        assert [f['shift_id'] for f in order_findings(candidate)] == [fixed_duty]
        in_run = {**candidate, '_order_kept_assignments': {(fixed_duty, incumbent)}}
        assert evaluate(in_run)['valid']
        result = engine(overlapping_cover)
        assert 'required_cover_repair' not in result
        candidate = feasible(overlapping_cover, result)
        assert [p['person_id'] for p in shift(candidate, ids[overlap['earlier']])['participants']] == [
            ids[overlap['qualified']]]
        assert len(shift(candidate, ids[overlap['later']])['participants']) == 1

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
    return {'assertions': {'validator', 'counterfactual', 'required_cover', 'unqualified_earlier',
                           'fixed_cover', 'overlapping_cover', 'seed_robustness'},
            'bindings': {'order': len(observed['with_exception'] - observed['strict'])}}
