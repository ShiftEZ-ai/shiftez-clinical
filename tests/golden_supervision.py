"""Uncapped named supervision: both schedulers and the draft check read one resolved trainee cap."""
from copy import deepcopy

from packages.contracts.schemas import PolicyDefinition
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.generation import generate as basic_generate
from packages.domain.input_manifest import digest
from packages.domain.rule_effects import observed_effect
from packages.domain.validation import evaluate, finding_observations, prepare_assignment_trials
from tests.golden_checks import disabled, feasible, register_check, shift, solve
from tests.golden_safety import policy, resolve, witness
from tests.scheduler_departments import apply


def errors(data, expected):
    """Error findings matching every expected field; detail is matched as a subset."""
    rows = [row for row in finding_observations(evaluate(data)) if row['severity'] == 'error'
            and all(row.get(key) == value for key, value in expected.items() if key != 'detail')
            and all(row['detail'].get(key) == value for key, value in expected.get('detail', {}).items())]
    assert rows, (expected, [row for row in evaluate(data)['findings'] if row['severity'] == 'error'])
    return rows


SUPERVISION_CODES = {'SUPERVISOR_CAPACITY', 'SUPERVISION_GAP', 'SUPERVISION_PAIRING'}


def supervision_codes(data, sid):
    return SUPERVISION_CODES & {row['code'] for row in evaluate(data)['findings'] if row['shift_id'] == sid}


def with_cap(data, type_id, cap):
    trial = deepcopy(data)
    rows = [trial['types'][type_id], *(row['type_snapshot'] for row in trial['shifts']
                                       if row['assignment_type_id'] == type_id)]
    for row in rows:
        row['definition']['supervision']['trainees_per_supervisor'] = cap
    return trial


def trainees(data, sid):
    return [p for p in shift(data, sid)['participants'] if p['participation'] == 'trainee']


def named(data, sid, supervisor):
    rows = trainees(data, sid)
    assert all(p['supervisor_person_id'] == supervisor for p in rows), rows
    return len(rows)


def check_quota_prechecks(data, ids, expected, seed):
    # The fixed supervisor has an applicable minimum even when no trainee can enter the duty.
    no_trainees = {**data, 'generation_scope': {'conditions': {'conditions': [
        {'field': 'person_ids', 'values': expected['supervisor_only']}]}, 'protection': 'rebalance_selected'}}
    capped = deepcopy(data)
    limit = policy(capped, ids['limit'])
    limit['kind'] = 'supervision_limit'
    limit['definition'] = PolicyDefinition.model_validate({**limit['definition'],
        'rule': {'kind': 'supervision_limit', **expected['capacity']}}).model_dump(mode='json')

    for trial, findings in ((data, []), (no_trainees, []), (capped, [expected['shortfall']])):
        rows = quota_shortfalls(prepare_assignment_trials(trial))
        assert all(row['rule_ids'] == [ids['quota']] for row in rows), rows
        assert [(row['code'], row['person_ids'], row['required'], row['possible']) for row in rows] == [
            (row['code'], sorted(row['people']), row['required'], row['possible']) for row in findings]
        result = solve(trial, seed)
        assert [row['code'] for row in result.get('precheck_issues', ())] == [row['code'] for row in findings], result
        assert result['status'] in ('candidate_feasible', 'candidate_with_gaps', 'requirements_conflict'), result


@register_check
def check_uncapped_supervision(data, ids, spec):
    expected, sid, tid, rid = spec['expect'], ids['duty'], ids['duty_type'], ids['limit']
    safety = resolve(expected['safety'], ids)
    supervisor = safety['uncapped']['supervisor']
    # The API stored and returned an omitted cap, not a number standing in for one.
    assert data['types'][tid]['definition']['supervision']['trainees_per_supervisor'] is None
    assert shift(data, sid)['type_snapshot']['definition']['supervision']['trainees_per_supervisor'] is None
    check_quota_prechecks(data, ids, resolve(expected['quota_precheck'], ids), expected['seed_robustness']['seeds'][0])
    data = disabled(data, ids['quota'])

    boundary = witness(data, ids, expected['boundary'])
    assert evaluate(boundary)['valid'], evaluate(boundary)
    broken = witness(data, ids, expected['validator'])
    errors(broken, {**resolve(expected['validator']['finding'], ids), 'rule_id': rid})
    # One qualified supervisor named for every trainee present is complete supervision with no cap.
    assert not supervision_codes(broken, sid), evaluate(broken)

    capped = safety['capped']
    errors(with_cap(boundary, tid, capped['trainees_per_supervisor']), capped['finding'])
    errors(witness(data, ids, safety['unpaired']), safety['unpaired']['finding'])
    unqualified = deepcopy(boundary)
    unqualified['grants'] = [row for row in unqualified['grants'] if row['person_id'] != supervisor]
    errors(unqualified, safety['unqualified']['finding'])

    capped_boundary = with_cap(boundary, tid, capped['trainees_per_supervisor'])
    scoped_boundary = deepcopy(capped_boundary)
    scoped = policy(scoped_boundary, rid)
    scoped['kind'] = 'catalogue'
    scoped['definition'] = PolicyDefinition.model_validate({
        'rule': {'kind': 'catalogue', 'id': 'supervision', 'catalogue_version': 2,
            'lines': [{'id': rid, **safety['equivalent_scoped_cap'],
                       'numbers': {'max': {'value': capped['trainees_per_supervisor'], 'level': 'mandatory'}}}]},
    }).model_dump(mode='json')
    before, after = evaluate(capped_boundary), evaluate(scoped_boundary)
    capacities = [row for row in after['findings']
                  if row['code'] in {'SUPERVISOR_CAPACITY', 'SUPERVISOR_SCOPED_CAPACITY'}]
    assert {(row['code'], row['rule_id']) for row in capacities} == {
        ('SUPERVISOR_CAPACITY', None), ('SUPERVISOR_SCOPED_CAPACITY', rid)}
    counted = digest(sorted(row['person_id'] for row in trainees(capped_boundary, sid)))
    assert {row['supervision_population'] for row in capacities} == {counted}
    effect = observed_effect(before, after)
    assert effect['status'] == 'ready' and effect['mandatory'] == {'adds': 0, 'clears': 0}
    [recited] = effect['recited']
    assert recited['shift_id'] == sid and recited['rule_id_before'] is None and recited['rule_id_after'] == rid
    assert recited['line_number_after'] == 1

    bound = {'limit': set(), 'duty_type': set()}
    capped_data = with_cap(data, tid, capped['trainees_per_supervisor'])
    for seed in expected['seed_robustness']['seeds']:
        on = feasible(data, solve(data, seed))
        assert named(on, sid, supervisor) == safety['uncapped']['trainees']
        assert supervisor in {p['person_id'] for p in shift(on, sid)['participants']}
        off_data = disabled(data, rid)
        off = feasible(off_data, solve(off_data, seed))
        assert named(off, sid, supervisor) > safety['uncapped']['trainees']
        off['policies'] = data['policies']
        hits = errors(off, {**resolve(expected['counterfactual'], ids), 'rule_id': rid})
        bound['limit'].update((row['shift_id'], row['start'], row['end']) for row in hits)
        # The same duty type with a numeric cap keeps fewer trainees under one supervisor.
        result = solve(capped_data, seed)
        limited = apply(capped_data, {key: result.get(key, []) for key in ('additions', 'removals')})
        assert named(limited, sid, supervisor) <= capped['solver_trainees']
        bound['duty_type'].update(p['person_id'] for p in trainees(on, sid)
                                  if p['person_id'] not in {q['person_id'] for q in trainees(limited, sid)})
    basic = feasible(data, basic_generate(deepcopy(data), 5, deterministic=True))
    assert named(basic, sid, supervisor) == safety['uncapped']['trainees']
    return {'assertions': {'boundary', 'validator', 'counterfactual', 'seed_robustness', 'safety'},
            'bindings': {key: len(value) for key, value in bound.items()}}
