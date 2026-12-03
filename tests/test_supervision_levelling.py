"""Session-local supervision levelling; CI runs these on the supported toolchain."""

import time
from itertools import combinations
from uuid import uuid4

import pytest

from packages.contracts.schemas import CatalogueRule, SpreadEvenly
from packages.domain.supervision_levelling import levelled_finding, levelled_pairing


def test_spread_evenly_is_a_catalogue_line_with_a_configurable_gap():
    line = {'id': str(uuid4()), 'numbers': {'max': {'value': 1, 'level': 'mandatory'}},
            'settings': {'spread_evenly': {'holder': 'supervisors', 'within': 'session', 'mode': 'levelled'}}}
    rule = CatalogueRule(kind='catalogue', id='spread_evenly', catalogue_version=2,
                         settings={'spread_evenly': {'holder': 'supervisors', 'within': 'session', 'mode': 'levelled'}},
                         lines=[line])
    assert rule.lines[0].numbers['max'].value == 1
    assert SpreadEvenly(kind='spread_evenly', mode='maximum_gap', maximum_gap=7).maximum_gap == 7
    assert SpreadEvenly(kind='spread_evenly', mode='levelled', maximum_gap=0).maximum_gap == 0
    with pytest.raises(ValueError, match='maximum gap of 1 or less'):
        SpreadEvenly(kind='spread_evenly', mode='levelled', maximum_gap=2)


def test_five_trainees_and_three_supervisors_level_to_two_two_one():
    result = levelled_pairing(['t1', 't2', 't3', 't4', 't5'], ['s1', 's2', 's3'])
    assert sorted(result['counts'].values()) == [1, 2, 2]
    assert result['reason'] is None


def test_seven_trainees_and_three_supervisors_level_to_three_two_two():
    result = levelled_pairing([f't{i}' for i in range(7)], ['s1', 's2', 's3'])
    assert sorted(result['counts'].values()) == [2, 2, 3]
    assert result['reason'] is None


def test_allowed_rank_restrictions_are_respected_before_levelling():
    eligible = {'t1': {'s1'}, 't2': {'s1', 's2'}, 't3': {'s2', 's3'}, 't4': {'s2', 's3'}}
    result = levelled_pairing(list(eligible), ['s1', 's2', 's3'], eligible=eligible)
    assert result['reason'] is None
    assert all(result['assignment'][trainee] in supervisors for trainee, supervisors in eligible.items())
    assert max(result['counts'].values()) - min(result['counts'].values()) <= 1


def test_capacity_cap_reports_impossible_levelled_assignment():
    result = levelled_pairing([f't{i}' for i in range(5)], ['s1', 's2', 's3'],
                              capacities={'s1': 1, 's2': 1, 's3': 1})
    assert result['reason'] == 'capacity'


def test_solver_and_validator_share_the_same_levelled_result():
    trainees, supervisors = [f't{i}' for i in range(5)], ['s1', 's2', 's3']
    result = levelled_pairing(trainees, supervisors)
    assert levelled_finding(trainees, supervisors, result['assignment']) is None
    skewed = {**result['assignment'], 't1': 's1', 't2': 's1', 't3': 's1'}
    finding = levelled_finding(trainees, supervisors, skewed)
    assert finding and finding['reason'] == 'imbalance'
    strict = levelled_finding(trainees, supervisors, result['assignment'], maximum_gap=0)
    assert strict and strict['reason'] == 'unavoidable_gap'


@pytest.mark.parametrize('left,right,extra_trainee,symbolic,feasible', [
    (0, 1, None, False, True),
    (2, 0, None, False, False),
    (0, 2, False, False, False),
    (2, 0, True, False, True),
    (2, 0, False, True, False),
    (2, 0, True, True, True),
])
def test_weekly_spread_enforces_the_gap_only_for_comparable_supervisors(left, right, extra_trainee, symbolic, feasible):
    from ortools.sat.python import cp_model
    from packages.domain.cp_sat import add_weekly_spread

    model = cp_model.CpModel()
    policy = {'id': 'weekly', 'name': 'Weekly supervision', 'revision': 1,
              'definition': {'rule': {'kind': 'spread_evenly', 'within': 'calendar_week'}}}
    opportunities = [(1, {'first': ((), 1), 'second': ((), 1)})]
    if extra_trainee is not None:
        active = model.new_bool_var('extra_trainee')
        model.add(active == int(extra_trainee))
        opportunities.append((active, {'first': ((), 1)}))
    first = left
    if symbolic:
        first = model.new_int_var(0, 2, 'first_load')
        model.add(first == left)
    loads = {'first': {0: first}, 'second': {0: right}}

    add_weekly_spread(model, {}, policy, (), opportunities, loads, None, None, lambda: None)
    expected = cp_model.OPTIMAL if feasible else cp_model.INFEASIBLE
    assert cp_model.CpSolver().solve(model) == expected


def _pairwise_opportunity_bound(model, opportunities, loads, gap):
    """Reference the original per-pair, per-opportunity guard."""
    pairs = {pair for _, holders in opportunities for pair in combinations(sorted(holders), 2)
             if holders[pair[0]][0] == holders[pair[1]][0]}
    for left, right in sorted(pairs):
        comparable = []
        for member, holders in opportunities:
            lhs_profile, lhs = holders.get(left, (None, 0))
            rhs_profile, rhs = holders.get(right, (None, 0))
            if lhs is rhs and lhs_profile == rhs_profile:
                continue
            delta = lhs - rhs if None in (lhs_profile, rhs_profile) or lhs_profile == rhs_profile else lhs + rhs
            if isinstance(delta, int):
                if not delta:
                    continue
                if isinstance(member, int):
                    break
                comparable.append(member.Not())
                continue
            different = model.new_bool_var('opportunity_differs')
            model.add(delta != 0).only_enforce_if(different)
            model.add(delta == 0).only_enforce_if(different.Not())
            if not isinstance(member, int):
                active_difference = model.new_bool_var('active_opportunity_differs')
                model.add_min_equality(active_difference, [member, different])
                different = active_difference
            comparable.append(different.Not())
        else:
            model.add_linear_constraint(loads[left][0] - loads[right][0], -gap, gap).only_enforce_if(comparable)


@pytest.mark.parametrize('symbolic', [False, True])
def test_packed_weekly_spread_has_the_pairwise_feasible_set(symbolic):
    from ortools.sat.python import cp_model
    from packages.domain.cp_sat import add_weekly_spread
    from packages.domain.solver_provenance import requirement

    policy = {'id': 'weekly', 'name': 'Weekly supervision', 'revision': 1,
              'definition': {'rule': {'kind': 'spread_evenly', 'within': 'calendar_week', 'maximum_gap': 1}}}

    def feasible_set(packed):
        model = cp_model.CpModel()
        data = {}
        tracked = []

        def choice():
            if not symbolic:
                return 1
            term = model.new_bool_var('present')
            tracked.append(term)
            return term

        shared = {pid: ((), 1) for pid in ('a', 'b', 'c')}
        different_profile = (((), 2, 0, ()),)
        holders = {'a': ((), choice()), 'b': ((), choice()), 'c': (different_profile, choice())}
        opportunities = [(1, shared)]
        if symbolic:
            # Distinguishing opportunities must remain visible beyond the first packed key.
            for _ in range(24):
                present = model.new_bool_var('common_presence')
                model.add(present == 1)
                opportunities.append((1, {pid: ((), present) for pid in shared}))
        opportunities.extend((choice(), holders) for _ in range(3))
        opportunities.append((choice(), {'a': holders['a'], 'b': holders['b']}))
        loads = {pid: {0: model.new_int_var(0, 2, 'load')} for pid in shared}
        tracked.extend(terms[0] for terms in loads.values())
        if packed:
            add_weekly_spread(model, data, policy, ('duty',), opportunities, loads, None, None, lambda: None)
            explained = [requirement(c.name, data) for c in model.proto.constraints if c.name]
            people = {tuple(row['person_ids']) for row in explained}
            assert people == ({('a', 'b'), ('a', 'c'), ('b', 'c')} if symbolic else {('a', 'b')})
            assert all(row['session_ids'] == ['duty'] for row in explained)
        else:
            _pairwise_opportunity_bound(model, opportunities, loads, 1)

        class Solutions(cp_model.CpSolverSolutionCallback):
            def __init__(self):
                super().__init__()
                self.rows = set()

            def on_solution_callback(self):
                self.rows.add(tuple(self.value(term) for term in tracked))

        solver = cp_model.CpSolver()
        solver.parameters.enumerate_all_solutions = True
        solver.parameters.num_search_workers = 1
        solver.parameters.max_deterministic_time = 5
        solutions = Solutions()
        assert solver.solve(model, solutions) == cp_model.OPTIMAL
        return solutions.rows, len(model.proto.variables), len(model.proto.constraints)

    old, old_variables, old_constraints = feasible_set(False)
    new, new_variables, new_constraints = feasible_set(True)
    assert new == old
    if symbolic:
        assert new_variables < old_variables
        assert new_constraints < old_constraints


def test_dense_weekly_spread_model_size_is_bounded_at_department_scale():
    from ortools.sat.python import cp_model
    from packages.domain.cp_sat import add_weekly_spread

    model = cp_model.CpModel()
    policy = {'id': 'weekly', 'name': 'Weekly supervision', 'revision': 1,
              'definition': {'rule': {'kind': 'spread_evenly', 'within': 'calendar_week'}}}
    supervisors = range(100)
    weeks, sessions_per_week = 4, 133
    chunks = (sessions_per_week + 23) // 24  # Each uniform opportunity is one bit.
    weekly_additions = [0, 0]
    for _ in range(weeks):
        loads = {pid: {} for pid in supervisors}
        opportunities = []
        for duty in range(sessions_per_week):
            holders = {}
            for pid in supervisors:
                present = model.new_bool_var('supervisor_present')
                holders[pid] = ((), present)
                loads[pid][duty] = present
            opportunities.extend((model.new_bool_var('trainee_present'), holders) for _ in range(3))
        before = len(model.proto.variables), len(model.proto.constraints)
        add_weekly_spread(model, {}, policy, (), opportunities, loads, None, None, lambda: None)
        weekly_additions[0] += len(model.proto.variables) - before[0]
        weekly_additions[1] += len(model.proto.constraints) - before[1]

    assert model.validate() == ''
    pairs = len(supervisors) * (len(supervisors) - 1) // 2
    assert sum(row.name.startswith('policy:') for row in model.proto.constraints) == weeks * pairs
    linear = len(supervisors) * (sessions_per_week + chunks + 1) + sessions_per_week
    variables, constraints = weekly_additions
    assert 0 < variables <= weeks * (linear + pairs * chunks)
    assert 0 < constraints <= weeks * (linear + pairs * (2 * chunks + 1))


@pytest.mark.cpu_budget
def test_department_scale_pairing_helper_stays_bounded():
    began = time.process_time()
    for session in range(500):
        levelled_pairing([f't{session}-{i}' for i in range(5)], ['s1', 's2', 's3'])
    elapsed = time.process_time() - began
    # CI records the actual value; this generous budget catches accidental
    # rota-wide scans while remaining independent of CP-SAT search time.
    from tests.test_performance_budget import python_budget
    assert elapsed < python_budget(2)
