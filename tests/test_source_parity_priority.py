"""Configured fill stages prefer existing demand without rewarding surplus work."""
import time

import pytest
from ortools.sat.python import cp_model

from packages.domain.cp_sat import generate as cp_generate
from packages.domain.generation import generate as greedy_generate
from packages.domain.fill_priority import FillPriority
from packages.domain.solver_control import SolverControl


@pytest.mark.parametrize('engine', [greedy_generate, cp_generate])
def test_configured_fill_stage_precedes_candidate_preference_and_keeps_safety(h, engine):
    earlier, preferred = h.seed['people'][:2]
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'person_id': earlier}, 'advisory')
    h.policy({'kind': 'allocation_preference', 'priority': 100}, {'person_id': preferred}, 'advisory')
    duty = h.configure('assignment_types', {'name': 'Single required place', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    workspace = h.shift(h.workspace(), people=[], typ=duty['id'])['workspace']
    data = h.snapshot(workspace)
    data['people'] = {pid: data['people'][pid] for pid in (earlier, preferred)}
    personal_only = {**data, 'policies': [p for p in data['policies']
                     if not p['definition']['rule'].get('session_priority')]}
    assert engine(personal_only)['additions'][0]['participant']['person_id'] == preferred
    assert [r['participant']['person_id'] for r in engine(data)['additions']] == [earlier]
    data['generation_options'] = {'allocation_order': 'tiered'}
    staged = engine(data)
    assert staged['status'] == 'candidate_feasible', staged
    assert [r['participant']['person_id'] for r in staged['additions']] == [earlier]
    data['availability'].append({'id': 'unavailable-fixture', 'person_id': earlier, 'kind': 'recorded_leave',
        'start': data['shifts'][0]['start'], 'end': data['shifts'][0]['end']})
    fallback = engine(data)
    assert fallback['status'] == 'candidate_feasible', fallback
    assert [r['participant']['person_id'] for r in fallback['additions']] == [preferred]


@pytest.mark.parametrize('engine', [greedy_generate, cp_generate])
@pytest.mark.parametrize('metric, amount', [('duties', 1), ('reserved_hours', 4), ('session_units', 1)])
def test_fill_stage_uses_quota_demand_and_never_creates_unrequested_work(h, engine, metric, amount):
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'person_id': person, 'service_ids': [h.seed['services'][1]]}, 'advisory')
    h.policy({'kind': 'allocation_preference', 'priority': 100},
             {'person_id': person, 'service_ids': [h.seed['services'][0]]}, 'advisory')
    duty = h.configure('assignment_types', {'name': 'Optional demand pool', 'starts_on': '2020-01-01',
        'definition': {'requirements': []}})['record']
    workspace = h.shift(h.workspace(), people=[], typ=duty['id'])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
        people=[], typ=duty['id'], service=1)['workspace']
    data = h.snapshot(workspace)
    data['people'] = {person: data['people'][person]}
    data['generation_options'] = {'allocation_order': 'tiered'}
    empty = engine(data)
    assert empty['status'] == 'candidate_feasible', empty
    assert not empty['additions']
    if engine is cp_generate:
        assert not any(row['name'].startswith('fill:') for row in empty['objectives'])
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': metric, 'comparison': 'target', 'amount': amount}, {'person_id': person}, 'advisory')
    quota_workspace = h.shift(h.workspace(), people=[], typ=duty['id'])['workspace']
    quota_workspace = h.shift(quota_workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                               people=[], typ=duty['id'], service=1)['workspace']
    data = h.snapshot(quota_workspace)
    data['people'] = {person: data['people'][person]}
    data['generation_options'] = {'allocation_order': 'tiered'}
    result = engine(data)
    assert result['status'] == 'candidate_feasible', result.get('issues', result.get('validation'))
    assert len(result['additions']) == 1
    assert result['additions'][0]['participant']['start'].startswith('2026-10-05')


@pytest.mark.parametrize('extra', [0, 1])
def test_fill_stage_objective_never_improves_by_adding_surplus(extra):
    model = cp_model.CpModel()
    first, kept = model.new_bool_var('first'), model.new_constant(1)
    choices = {('duty', 'first'): first, ('duty', 'kept'): kept}
    priorities = FillPriority(model, {('duty', 'first'): 1, ('duty', 'kept'): 0}, include_unranked=True)
    priorities.target([(1, value, [(key, value)]) for key, value in choices.items()], 1)
    ranked, unranked = (sum(terms) for _, terms, _ in priorities.objectives())
    model.add(first == extra)
    model.minimize(ranked + unranked)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.value(ranked) == 1000  # The kept person already meets the single required place.
    assert solver.value(unranked) == 0


@pytest.mark.parametrize('kind', ['pooled', 'conditional', 'distinct_seat', 'companion_pair'])
@pytest.mark.parametrize('extra', [0, 1])
def test_derived_cover_reserves_fixed_credit(kind, extra):
    model = cp_model.CpModel()
    kept, ranked = ('duty', 'kept'), ('duty', 'ranked')
    choices = {kept: model.new_constant(1), ranked: model.new_bool_var('ranked')}
    retained_cover = model.new_bool_var('retained_cover')
    ranked_cover = model.new_bool_var('ranked_cover')
    sources = [(kept, retained_cover)]
    active = 1
    if kind == 'pooled':
        peer = ('other-duty', 'kept')
        choices[peer] = model.new_bool_var('peer')
        model.add(choices[peer] == extra)
        model.add_max_equality(retained_cover, [choices[kept], choices[peer]])
        sources = [(key, choices[key]) for key in (kept, peer)]
        model.add(ranked_cover == choices[ranked])
    elif kind == 'distinct_seat':
        model.add(retained_cover <= choices[kept])
        model.add(ranked_cover <= choices[ranked])
        model.add(retained_cover + ranked_cover >= 1)
        sources = [(kept, choices[kept])]
    else:
        qualifier = model.new_bool_var('cover_qualifier')
        model.add(qualifier == 1)
        model.add_min_equality(retained_cover, [choices[kept], qualifier])
        model.add_min_equality(ranked_cover, [choices[ranked], qualifier])
        if kind == 'companion_pair':
            active = qualifier
    model.add(choices[ranked] == extra)
    tiers = dict.fromkeys(choices, 10)
    tiers[kept] = 0
    priorities = FillPriority(model, tiers, choices, include_unranked=True)
    priorities.target([(1, retained_cover, sources), (1, ranked_cover, [(ranked, ranked_cover)])], 1, active)
    fixed_terms = [term for _, terms, _ in priorities.fixed_objectives() for term in terms]
    fixed = sum(fixed_terms) if fixed_terms else 0
    first, unranked = (sum(terms) for _, terms, _ in priorities.objectives())
    model.minimize(1001 * fixed + first + unranked)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    if fixed_terms:
        assert solver.value(fixed) == 0
    assert (solver.value(first), solver.value(unranked)) == (1000, 0)


@pytest.mark.parametrize('kind', ['pooled', 'conditional', 'distinct_seat', 'companion_pair'])
@pytest.mark.parametrize('tiered', [True, False], ids=['tiered', 'weighted'])
def test_derived_cover_allows_tiered_trainee_without_buying_rank_credit(kind, tiered):
    model = cp_model.CpModel()
    supervisor, trainee = ('duty', 'supervisor'), ('duty', 'trainee')
    choices = {supervisor: model.new_bool_var('supervisor'), trainee: model.new_bool_var('trainee')}
    model.add(choices[supervisor] == 1)
    model.add(choices[trainee] == 1)
    sup_cover = model.new_bool_var('sup_cover')
    tr_cover = model.new_bool_var('tr_cover')
    sources = [(supervisor, sup_cover)]
    tr_sources = [(trainee, tr_cover)]
    active = 1
    if kind == 'pooled':
        peer = ('other-duty', 'supervisor')
        choices[peer] = model.new_bool_var('peer')
        model.add(choices[peer] == 0)
        model.add_max_equality(sup_cover, [choices[supervisor], choices[peer]])
        sources = [(key, choices[key]) for key in (supervisor, peer)]
        model.add(tr_cover == choices[trainee])
        tr_sources = [(trainee, choices[trainee])]
    elif kind == 'distinct_seat':
        model.add(sup_cover == choices[supervisor])
        model.add(tr_cover == choices[trainee])
        sources = [(supervisor, choices[supervisor])]
        tr_sources = [(trainee, choices[trainee])]
    else:
        qualifier = model.new_bool_var('cover_qualifier')
        model.add(qualifier == 1)
        model.add_min_equality(sup_cover, [choices[supervisor], qualifier])
        model.add_min_equality(tr_cover, [choices[trainee], qualifier])
        if kind == 'companion_pair':
            active = qualifier
    pair = model.new_bool_var('tiered_pair')
    model.add(pair == 1)
    tiers = dict.fromkeys(choices, 0)
    tiers[trainee] = 10
    priorities = FillPriority(model, tiers, choices, include_unranked=True,
                              tiered_trainees=(lambda key: pair if key == trainee else None) if tiered else None)
    priorities.target([(1, sup_cover, sources), (1, tr_cover, tr_sources)], 1, active)
    first, unranked = (sum(terms) for _, terms, _ in priorities.objectives())
    model.minimize(1001 * first + unranked)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.value(first) == 1000
    assert solver.value(unranked) == (0 if tiered else 2000)


@pytest.mark.parametrize('engine', [greedy_generate, cp_generate])
def test_weighted_quantity_quota_prefers_ranked_multi_shift_cover(h, engine):
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'person_id': person, 'service_ids': [h.seed['services'][1]]}, 'advisory')
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'metric': 'reserved_hours', 'comparison': 'target', 'amount': 8},
             {'person_id': person}, 'advisory')
    duty = h.configure('assignment_types', {'name': 'Quota shift pool', 'starts_on': '2020-01-01',
        'definition': {'requirements': []}})['record']['id']
    workspace = h.shift(h.workspace(), start='2026-10-05T08:00:00+02:00', end='2026-10-05T16:00:00+02:00',
                        people=[], typ=duty, service=0)['workspace']
    workspace = h.shift(workspace, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00',
                        people=[], typ=duty, service=1)['workspace']
    workspace = h.shift(workspace, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00',
                        people=[], typ=duty, service=1)['workspace']
    data = h.snapshot(workspace)
    data['people'] = {person: data['people'][person]}
    data['generation_options'] = {'allocation_order': 'tiered'}
    result = engine(data)
    assert result['status'] == 'candidate_feasible', result
    days = sorted(row['participant']['start'][:10] for row in result['additions'])
    assert days == ['2026-10-06', '2026-10-07'], result


def test_zero_fill_time_share_still_allows_weighted_quota_fill(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'person_id': person}, 'advisory')
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'metric': 'duties', 'comparison': 'target', 'amount': 1},
             {'person_id': person}, 'advisory')
    duty = h.configure('assignment_types', {'name': 'Quota optional duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 2}]}})['record']['id']
    workspace = h.shift(h.workspace(), people=[], typ=duty)['workspace']
    data = h.snapshot(workspace)
    data['people'] = {person: data['people'][person]}
    data['generation_options'] = {'allocation_order': 'tiered', 'fill_tier_time_share': 0}
    result = cp_generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert len(result['additions']) == 1, result
    fill_rows = [row for row in result['objectives'] if row['name'].startswith('fill:')]
    assert fill_rows and all(row['search_status'] == 'NOT_RUN' for row in fill_rows), fill_rows


@pytest.mark.parametrize('engine', [greedy_generate, cp_generate])
def test_higher_stage_ranked_cover_precedes_optional_trainee_place(h, engine):
    supervisor, trainee, other = h.seed['people'][:3]
    trainee_cat = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']['id']
    h.command('coordinator', 'membership.create', {
        'person_id': trainee, 'category_id': trainee_cat, 'starts_on': '2020-01-01'})
    supervision = {'trainee_category_ids': [trainee_cat], 'capability_id': h.seed['capability'],
                   'trainees_per_supervisor': 1, 'require_pairing': True}
    supervised = h.configure('assignment_types', {'name': 'Supervised clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}], 'supervision': supervision}})['record']['id']
    mandatory = h.configure('assignment_types', {'name': 'Required solo cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 20},
             {'person_id': trainee, 'assignment_type_id': mandatory}, 'advisory')
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'
    workspace = h.shift(h.workspace(), start=start, end=end, people=[], typ=mandatory)['workspace']
    workspace = h.shift(workspace, start=start, end=end, people=[supervisor], typ=supervised, location=1)['workspace']
    data = h.snapshot(workspace)
    from tests.test_engine_workload_review import policy as synthetic_policy
    data['policies'].append(synthetic_policy(data, {
        'kind': 'catalogue', 'id': 'allocation_order', 'catalogue_version': 2,
        'lines': [{
            'id': '00000000-0000-4000-8000-000000009991', 'starts_on': '2020-01-01',
            'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [trainee]}]},
            'where': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [supervised]}]},
            'numbers': {'session_priority': {'value': 10, 'level': 'medium'}},
            'settings': {'allocation_preference': {'trainee_place': 1, 'supervisor_ids': [supervisor]}},
        }],
    }))
    data['people'] = {pid: data['people'][pid] for pid in (supervisor, trainee, other)}
    data['generation_options'] = {'allocation_order': 'tiered', 'shortlist_width': 0}
    result = engine(data, 5, deterministic=True) if engine is cp_generate else engine(data, 5)
    assert result['status'] == 'candidate_feasible', result
    by_type = {s['assignment_type_id']: s['id'] for s in data['shifts']}
    trainee_shifts = [row['shift_id'] for row in result['additions'] if row['participant']['person_id'] == trainee]
    assert trainee_shifts == [by_type[mandatory]], result


@pytest.mark.parametrize('allocation_order', ['tiered', 'weighted'])
@pytest.mark.parametrize('engine', [greedy_generate, cp_generate])
def test_partial_fixed_cover_does_not_suppress_triggered_service_group_work(h, engine, allocation_order):
    fixed_person, helper, trigger = h.seed['people'][:3]
    cover_duty = h.configure('assignment_types', {'name': 'Main cover duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']['id']
    trigger_duty = h.configure('assignment_types', {'name': 'Trigger optional duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 1}]}})['record']['id']
    h.policy({'kind': 'minimum_cover', 'minimum': 2, 'aggregation': 'service_group', 'when_person_ids': [trigger]},
             {'service_ids': h.seed['services'][:2]}, 'mandatory')
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'person_id': trigger, 'assignment_type_id': trigger_duty}, 'advisory')
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'metric': 'duties', 'comparison': 'target', 'amount': 1},
             {'person_id': trigger}, 'advisory')
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'
    workspace = h.shift(h.workspace(), start=start, end=end, people=[fixed_person], typ=cover_duty, service=0)['workspace']
    workspace = h.shift(workspace, start=start, end=end, people=[], typ=trigger_duty, service=1, location=1)['workspace']
    data = h.snapshot(workspace)
    data['people'] = {pid: data['people'][pid] for pid in (fixed_person, helper, trigger)}
    data['generation_options'] = {'allocation_order': allocation_order, 'shortlist_width': 0}
    result = engine(data, 5, deterministic=True) if engine is cp_generate else engine(data, 5)
    assert result['status'] == 'candidate_feasible', result
    by_type = {s['assignment_type_id']: s['id'] for s in data['shifts']}
    trigger_shifts = [row['shift_id'] for row in result['additions'] if row['participant']['person_id'] == trigger]
    assert trigger_shifts == [by_type[trigger_duty]], result


def test_saved_staffing_leaves_credit_and_cost_for_fill_optimization(h, monkeypatch):
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'person_id': person}, 'advisory')
    duty = h.configure('assignment_types', {'name': 'Single ranked place', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    data = h.snapshot(h.shift(h.workspace(), typ=duty['id'], people=[])['workspace'])
    data['people'] = {person: data['people'][person]}
    [shift] = data['shifts']
    saved = {'checkpoint_assignments': [[shift['id'], person]]}
    run, repaired = SolverControl.solve, []

    def solve(control, solver, model, tier):
        if tier != 'repair':
            return run(control, solver, model, tier)
        assert not model.has_objective()
        variables = {name: [index for index, var in enumerate(model.proto.variables) if var.name == name]
                     for name in ('fill_stage_credit', 'fill_stage_cost')}
        [credit_index], [cost_index] = variables.values()
        # With staffing fixed, either credit is feasible at the upper cost. Start with the uncredited seed.
        for credit in (1, 0):
            probe = model.clone()
            probe.add(probe.get_int_var_from_proto_index(credit_index) == credit)
            probe.add(probe.get_int_var_from_proto_index(cost_index) == 1000)
            status = run(control, solver, probe, tier)
            assert status == cp_model.OPTIMAL
        repaired.append(status)
        return status

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = cp_generate(data, 5, deterministic=True, resume_state=saved)
    assert repaired == [cp_model.OPTIMAL]
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    assert [row['participant']['person_id'] for row in result['additions']] == [person]
    [fill] = [row for row in result['objectives'] if row['name'].startswith('fill:mandatory_cover:')]
    assert fill['value'] == 0 and fill['search_status'] == 'OPTIMAL' and fill['proven_optimal']


@pytest.mark.parametrize('engine', [greedy_generate, cp_generate])
def test_tiered_fill_leaves_satisfied_unbounded_staffing_alone(h, engine):
    earlier, kept = h.seed['people'][:2]
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'person_id': earlier}, 'advisory')
    duty = h.configure('assignment_types', {'name': 'Required cover without a maximum', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']
    workspace = h.shift(h.workspace(), people=[kept], typ=duty['id'])['workspace']
    data = h.snapshot(workspace)
    data['generation_options'] = {'allocation_order': 'tiered'}
    result = engine(data)
    assert result['status'] == 'candidate_feasible', result
    assert result['additions'] == result['removals'] == []


@pytest.fixture(scope='module')
def department_fill_credit():
    model = cp_model.CpModel()
    shifts = {str(sid): {'id': str(sid)} for sid in range(500)}
    choices = {(sid, str(pid)): model.new_bool_var(f'{sid}:{pid}') for sid in shifts for pid in range(150)}
    started = time.process_time()
    priorities = FillPriority(model, {key: int(key[1]) % 3 for key in choices}, include_unranked=True)
    for sid in shifts:
        priorities.target([(1, choices[sid, str(pid)], [((sid, str(pid)), choices[sid, str(pid)])])
            for pid in range(150)], 3)
    elapsed = time.process_time() - started
    print('fill priority construction', {'cpu_seconds': elapsed, 'variables': len(model.proto.variables),
        'constraints': len(model.proto.constraints)})
    return model, priorities, len(choices), len(shifts), elapsed


def test_department_scale_fill_credit_construction_is_linear(department_fill_credit):
    model, priorities, places, shifts, _ = department_fill_credit
    assert len(model.proto.variables) < 2 * places + 5 * shifts
    assert len(model.proto.constraints) < 3 * places + 10 * shifts
    assert len(priorities.objectives()) == 3


@pytest.mark.cpu_budget
def test_department_scale_fill_credit_construction_cpu_budget(department_fill_credit):
    from tests.test_scheduler_performance import _budget
    elapsed = department_fill_credit[4]
    assert elapsed < _budget(20), elapsed
