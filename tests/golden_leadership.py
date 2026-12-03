"""Executed leadership witnesses: counts bind separately from continuity."""
import copy
from unittest.mock import patch

from ortools.sat.python import cp_model

from packages.domain.generation import generate as greedy
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import disabled, feasible, place, register_check, shift, solve


@register_check
def check_leadership(data, ids, spec):
    expected = spec['expect']
    [recurring] = [row for row in data['shifts'] if row.get('series_id') == ids['lead_series']]
    sid, rid = recurring['id'], ids['lead']
    [fixed] = recurring['participants']
    assert fixed['fixed'] and not fixed['team_lead'] and fixed['person_id'] == ids[expected['boundary_min']['fixed_assignee']]
    at = copy.deepcopy(data)
    place(at, sid, [ids['p0'], ids['p1']])
    duty = shift(at, sid)
    duty['participants'][0]['team_lead'] = True
    assert expected['boundary_min']['minimum'] == expected['boundary_max']['maximum'] == 1
    assert evaluate(at)['valid']

    def lead_errors(snapshot):
        return [f for f in finding_observations(evaluate(snapshot))
                if f['severity'] == 'error' and f.get('rule_id') == rid]

    missing = copy.deepcopy(at)
    shift(missing, sid)['participants'][0]['team_lead'] = False
    minimum = lead_errors(missing)
    assert minimum and {f['code'] for f in minimum} == {expected['boundary_min']['missing_code']}
    excess = copy.deepcopy(at)
    shift(excess, sid)['participants'][1]['team_lead'] = True
    maximum = lead_errors(excess)
    assert maximum and {f['code'] for f in maximum} == {expected['boundary_max']['excess_code']}

    handover = copy.deepcopy(excess)
    duty = shift(handover, sid)
    for p, (start, end) in zip(duty['participants'], expected['continuity']['gaps']):
        p['segments'] = [{'start': duty['start'], 'end': start}, {'start': end, 'end': duty['end']}]
    # The same cap in both witnesses isolates continuity from simultaneous headcount.
    policy = next(p for p in handover['policies'] if p['id'] == rid)
    for line in policy['definition']['rule']['lines']:
        line['numbers']['max']['value'] = expected['continuity']['maximum']
    whole = lead_errors(handover)
    assert {f['person_id'] for f in whole if f['code'] == expected['continuity']['whole_duty_code']} == {ids['p0'], ids['p1']}
    continuous = copy.deepcopy(handover)
    policy = next(p for p in continuous['policies'] if p['id'] == rid)
    for line in policy['definition']['rule']['lines']:
        line['settings']['team_lead_requirement']['continuity'] = 'continuous'
    assert evaluate(continuous)['valid'] is expected['continuity']['continuous_valid']
    assert evaluate(disabled(missing, rid))['valid'] is expected['counterfactual']['without_rule_valid']
    for seed in expected['seed_robustness']['seeds']:
        draft = feasible(data, solve(data, seed))
        flags = [p for p in shift(draft, sid)['participants'] if p.get('team_lead')]
        assert len(flags) == 1 and flags[0]['person_id'] in {ids['p0'], ids['p1']}
        assert shift(draft, sid)['participants'] == [{**fixed, 'team_lead': True}]
    proposal = greedy(data, 5)
    assert 'required_cover_repair' not in proposal
    draft = feasible(data, proposal)
    assert shift(draft, sid)['participants'] == [{**fixed, 'team_lead': True}]

    concurrent = expected['concurrent_leaders']
    members = [ids[key] for key in concurrent['duties']]
    shared = copy.deepcopy(at)
    for shift_id, people in zip(members, concurrent['assignments'], strict=True):
        place(shared, shift_id, [{'person_id': ids[person], 'team_lead': lead} for person, lead in people])
    assert evaluate(shared)['valid']

    separate = copy.deepcopy(shared)
    policy = next(p for p in separate['policies'] if p['id'] == rid)
    [line] = [row for row in policy['definition']['rule']['lines']
              if row['settings']['team_lead_requirement'].get('count_scope') == 'concurrent_duties']
    line['settings']['team_lead_requirement']['count_scope'] = 'duty'
    separate_gaps = lead_errors(separate)
    [gap] = separate_gaps
    assert (gap['code'], gap['shift_id'], gap['detail']['available']) == (
        concurrent['gap_code'], ids[concurrent['unled_duty']], 0)

    excess = copy.deepcopy(shared)
    shift(excess, ids[concurrent['unled_duty']])['participants'][0]['team_lead'] = True
    excess_gaps = lead_errors(excess)
    [gap] = excess_gaps
    assert gap['code'] == concurrent['gap_code']
    assert gap['detail']['scheduled'] == 2
    assert set(gap['detail']['affected_shift_ids']) == set(members)

    editable = copy.deepcopy(data)
    for shift_id in members:
        shift(editable, shift_id)['participants'] = []
    for seed in expected['seed_robustness']['seeds']:
        candidate = feasible(editable, solve(editable, seed))
        assert sum(bool(p.get('team_lead')) for shift_id in members
                   for p in shift(candidate, shift_id)['participants']) == 1
    repair = expected['checkpoint_repair']
    seed = expected['seed_robustness']['seeds'][0]
    saved_draft = copy.deepcopy(data)
    for shift_id in members:
        shift(saved_draft, shift_id)['participants'] = shift(shared, shift_id)['participants']
    checkpoints = []
    previous_run = {**saved_draft, 'generation_options': {**saved_draft['generation_options'], 'mode': 'fill_gaps'}}
    feasible(previous_run, solve(previous_run, seed, checkpoint=checkpoints.append))
    saved = {(duty, person) for duty, person in checkpoints[-1]['checkpoint_assignments'] if duty in members}
    assert saved == {(duty, ids[people[0][0]]) for duty, people in zip(members, concurrent['assignments'], strict=True)}

    probes = []
    run = SolverControl.solve

    def observe(control, solver, model, tier):
        status = run(control, solver, model, tier)
        if tier == 'repair':
            probes.append(status)
        return status

    with patch.object(SolverControl, 'solve', observe):
        for case in ('retained', 'replacement', 'widened'):
            current = copy.deepcopy(saved_draft)
            policy = next(p for p in current['policies'] if p['id'] == rid)
            [line] = [row for row in policy['definition']['rule']['lines']
                      if row['settings']['team_lead_requirement'].get('count_scope') == 'concurrent_duties']
            duty, leader = (ids[key] for key in repair[case])
            line['who']['conditions'][0]['values'] = [leader]
            checkpoint = checkpoints[-1]
            if case == 'widened':
                shift(current, duty)['participants'] = []
                checkpoint = {**checkpoint, 'checkpoint_assignments': [
                    pair for pair in checkpoint['checkpoint_assignments'] if pair[0] != duty]}
            assert any(f['shift_id'] in members for f in lead_errors(current))
            result = solve(current, seed, resume_state=checkpoint)
            assert result['preparation_reused'] is False
            candidate = feasible(current, result)
            assert result['validation']['valid'], result['validation']['findings']
            actual = {(shift_id, row['person_id']) for shift_id in members
                      for row in shift(candidate, shift_id)['participants']}
            if case == 'replacement':
                assert actual != saved and (duty, leader) in actual
            else:
                assert actual == saved
            assert [(shift_id, row['person_id']) for shift_id in members
                    for row in shift(candidate, shift_id)['participants'] if row.get('team_lead')] == [(duty, leader)]
            assert shift(candidate, sid)['participants'] == [{**fixed, 'team_lead': True}]
    assert len(probes) == 3 and probes[0] in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert probes[1] == cp_model.INFEASIBLE
    assert probes[2] in (cp_model.OPTIMAL, cp_model.FEASIBLE)

    return {'assertions': {'boundary_min', 'boundary_max', 'continuity', 'counterfactual', 'seed_robustness',
                           'concurrent_leaders', 'checkpoint_repair'},
            'bindings': {'lead': len(minimum) + len(maximum) + len(whole) + len(separate_gaps) + len(excess_gaps)}}
