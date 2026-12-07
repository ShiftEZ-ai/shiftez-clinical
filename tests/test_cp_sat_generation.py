import copy
from fractions import Fraction
from uuid import uuid4

import pytest
from ortools.sat.python import cp_model

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.cp_sat import canonical_order, generate, objective_bound
from packages.domain.cp_sat_score import ScoreModel, ScorePrecisionError, fractional_scale
from packages.domain.score import schedule_score
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate, finding_observations
from packages.contracts.schemas import MAX_WISH_POINTS
from .test_autoschedule_budget_api import budget_h  # noqa: F401


@pytest.mark.parametrize('case', ['coefficient', 'aggregate', 'duplicate', 'domain', 'compound'])
def test_score_model_rejects_unsafe_expression_bounds(case):
    model = cp_model.CpModel()
    x, y = model.new_bool_var('x'), model.new_bool_var('y')
    half = cp_model.INT_MAX // 4 + 1
    expression = {
        'coefficient': 2 * half * x,
        'aggregate': half * x + half * y,
        'duplicate': half * x + half * x,
        'domain': (cp_model.INT_MAX // 20 + 1) * model.new_int_var(0, 10, 'count'),
        'compound': half * x + half * y + 1,
    }[case]
    with pytest.raises(ScorePrecisionError, match='integer precision'):
        ScoreModel(model).var(expression)
    assert not model.has_objective()


def test_score_model_checks_native_output_domains_and_simplifies_fixed_values():
    model = cp_model.CpModel()
    q = ScoreModel(model)
    large = model.new_int_var(0, 2**62, 'large_count')
    with pytest.raises(ScorePrecisionError, match='integer precision'):
        q.maximum([0, large], 2**62)
    fixed = model.new_int_var(0, 0, 'fixed')
    half = cp_model.INT_MAX // 4 + 1
    assert q.var(3 * half * fixed) == 0
    assert q.bounds(half * (1 - model.new_bool_var('offset'))) == (0, half)
    assert q.var(2 * half) == 2 * half  # Python constants require no native intermediate.


def test_fractional_scale_preserves_safe_weights_signs_offsets_and_small_positive_terms():
    model = cp_model.CpModel()
    x, y = model.new_bool_var('x'), model.new_bool_var('y')
    count = model.new_int_var(-2, 4, 'count')
    a, b = fractional_scale([7, 1])
    model.minimize(a * (3 * x + 2 * (1 - x)) + b * (5 * count + y + 2))
    assert dict(zip(model.proto.objective.vars, model.proto.objective.coeffs)) == {x.index: 7, count.index: 5, y.index: 1}
    assert model.proto.objective.offset == 16
    assert not model.validate()
    model.minimize(ScoreModel(model).var((cp_model.INT_MAX // 2) * x))
    assert not model.validate()


def test_fractional_scale_preserves_max_budget_daily_costs_with_precise_preferences():
    model = cp_model.CpModel()
    small, large, allocation = [model.new_bool_var(name) for name in ('small', 'large', 'allocation')]
    daily = 1000 * (1 / MAX_WISH_POINTS) * 1.001 / 14
    factors = fractional_scale([daily, 100_000 * daily, Fraction(1, 100_000_000)])
    assert factors is not None
    model.minimize(sum(factor * variable for factor, variable in zip(factors, (small, large, allocation))))
    assert not model.validate()
    coefficients = dict(zip(model.proto.objective.vars, model.proto.objective.coeffs))
    assert coefficients[small.index] > 0
    assert coefficients[large.index] / coefficients[small.index] == pytest.approx(100_000, rel=0.00002)
    assert coefficients[allocation.index] > 0
    assert fractional_scale([1e-16]) is None


@pytest.mark.parametrize('allocation_scale', [1, 100_000_000, 1_000_000_000])
def test_repeating_wish_costs_fit_thousands_of_breaches_and_preserve_max_budget_ratios(allocation_scale):
    model = cp_model.CpModel()
    small, large, repeating, allocation = [model.new_bool_var(name) for name in ('small', 'large', 'repeating', 'allocation')]
    breaches = [model.new_bool_var('breach') for _ in range(4500)]
    daily = 3000 / MAX_WISH_POINTS
    parts = [(daily, [small]), (100_000 * daily, [large]), (3000 * 0.3 / 7, [repeating]),
             (30_000, breaches), (Fraction(1, allocation_scale), [allocation])]
    factors = fractional_scale([factor for factor, _ in parts])
    assert factors is not None
    terms = [factor * sum(costs) for factor, (_, costs) in zip(factors, parts)]
    model.minimize(sum(terms))
    assert not model.validate()
    coefficients = dict(zip(model.proto.objective.vars, model.proto.objective.coeffs))
    scale = coefficients[allocation.index] * allocation_scale
    for raw, variable in ((daily, small), (100_000 * daily, large), (3000 * 0.3 / 7, repeating)):
        assert coefficients[variable.index] / scale == pytest.approx(raw, rel=0.0001)
    assert coefficients[large.index] > coefficients[small.index] > 0
    # Guard the complete scaled tier, including repeated literals, before native multiplication.
    repeats = cp_model.INT_MAX // (2 * 30_000 * scale * len(breaches)) + 1
    with pytest.raises(ScorePrecisionError, match='integer precision'):
        ScoreModel(model).var(sum(terms) + factors[-2] * sum(breaches * repeats))


def test_session_day_proration_completes_across_distinct_parallel_clinics(h):
    from packages.domain.validation import evaluate
    from tests.scheduler_departments import distinct_clinic_session_quota_department

    data, policy_id, trainee = distinct_clinic_session_quota_department(h)
    assert len(data['people']) == 150 and len(data['shifts']) == 532
    first = data['shifts'][0]['start']
    assert len({sid for duty in data['shifts'] if duty['start'] == first for sid in duty['service_ids']}) == 9
    report = evaluate(data, quota_only=True, explain_findings=False)['quota_report']
    assert report['complete'], report
    amounts = {row['person_id']: row['amount'] for row in report['rows'] if row['policy_id'] == policy_id}
    assert len(amounts) >= 149
    assert {pid: amount for pid, amount in amounts.items() if amount} == {trainee: 1}
    result = generate(data, 60, deterministic=True, feasibility_only=True)
    assert result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}, result


def test_department_month_with_repeating_wishes_and_thousands_of_shape_breaches(h, monkeypatch):
    from datetime import timedelta
    from tests.scheduler_departments import START, department

    data, _ = department(h, 7, people=150, days=28, rules='none', leave_rate=0, clinics=9)
    policy = h.policy({'kind': 'run_length', 'minimum': 2, 'maximum': 5}, severity='advisory')
    policy['definition']['strength'] = 'critical'
    data['policies'].append(policy)
    data['wishes'] = [{'id': f'w{i}', 'person_id': pid, 'first_day': START.isoformat(),
                       'last_day': (START + timedelta(days=6)).isoformat(), 'kind': 'prefer_off',
                       'assignment_type_id': None, 'points': 3 * (1 + i % 2), 'weight': 0.3 * (1 + i % 2)}
                      for i, pid in enumerate(data['people'])]
    assert len(data['people']) == 150 and len(data['shifts']) == 532

    from packages.domain import cp_sat_score_preferences
    compile_patterns = cp_sat_score_preferences.add_patterns
    breaches = {}

    def counted_patterns(model, data, by_person, strengths, *, check=None, shape_breaches):
        result = compile_patterns(model, data, by_person, strengths, check=check, shape_breaches=shape_breaches)
        breaches.update(shape_breaches)
        return result

    monkeypatch.setattr(cp_sat_score_preferences, 'add_patterns', counted_patterns)

    def check_objectives(model, tiers):
        assert sum(len(flags) for flags in breaches.values()) > 4000
        assert len({pid for _, pid in breaches}) >= 149  # The one external rotation has no available duties.
        assert [name for name, _, _ in tiers] == ['coverage', 'desired_coverage', 'weighted']
        for _, terms, _ in tiers:
            assert terms
            model.minimize(sum(terms))
            assert not model.validate()
            assert all(abs(coefficient) <= cp_model.INT_MAX // 2 for coefficient in model.proto.objective.coeffs)

    assert generate(data, 60, deterministic=True, _on_objectives=check_objectives)['status'] == 'model_ready'


@pytest.mark.parametrize('complement', [False, True])
def test_large_integer_weighted_values_remain_exact_after_coverage(h, monkeypatch, complement):
    from packages.domain import cp_sat_score
    cost = 2**53 + 1
    typ = h.configure('assignment_types', {'name': 'Equal candidate clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    data = h.snapshot(h.shift(h.workspace(), typ=typ['id'], people=[])['workspace'])

    def large_weighted(model, components, weights, tie_multiplier):
        flag = model.new_bool_var('large_weighted_cost')
        model.add(flag == int(not complement))
        loss = model.new_int_var(0, cost, 'large_weighted_loss')
        model.add(loss == cost * (1 - flag if complement else flag))
        return [loss], cost

    monkeypatch.setattr(cp_sat_score, 'weighted_component', large_weighted)
    result = generate(data, 20, deterministic=True)
    assert result['status'] == 'candidate_feasible'
    assert result['optimality_proven']
    assert len(result['additions']) == 1
    assert [row['name'] for row in result['objectives']] == ['coverage', 'weighted']
    assert all(row['proven_optimal'] for row in result['objectives'])
    assert result['objectives'][0]['value'] == 0
    expected = result['weighted_tie_multiplier'] * cost + 1
    assert expected > 2**53 and expected % 2 == 1  # A float objective receipt would lose this last bit.
    assert result['objectives'][1]['value'] == expected
    assert objective_bound(cost, 0.1) == cost + cost // 1000


def test_score_model_uses_known_variable_bounds_and_checks_compound_terms(monkeypatch):
    model = cp_model.CpModel()
    x, y = model.new_bool_var('x'), model.new_int_var(-2, 4, 'y')
    flatten, calls = cp_model.FlatIntExpr, []

    def counted(term):
        calls.append(term)
        return flatten(term)

    monkeypatch.setattr(cp_model, 'FlatIntExpr', counted)
    q = ScoreModel(model)
    assert q.bounds(x) == (0, 1) and q.bounds(y) == (-2, 4) and q.bounds(2) == (2, 2)
    assert calls == []
    assert q.bounds(3 * x + y + 2) == (0, 9)
    assert len(calls) == 1


def test_static_configuration_failures_are_reported_before_search(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    original = h.snapshot(w)
    for code in ('TYPE_INACTIVE', 'LOCATION_CLOSED', 'RESOURCE_CAPACITY'):
        data = copy.deepcopy(original)
        shift = data['shifts'][0]
        if code == 'TYPE_INACTIVE':
            data['types'][shift['assignment_type_id']]['active'] = False
        elif code == 'LOCATION_CLOSED':
            data['closures'].append({'location_id': shift['location_id'], 'start': shift['start'], 'end': shift['end']})
        else:
            data['shifts'].extend({**copy.deepcopy(shift), 'id': f'additional-room-duty-{i}'} for i in range(2))
            data['focus_ids'] = [s['id'] for s in data['shifts']]
        stages = []
        result = generate(data, 5, progress=lambda p: stages.append(p['stage']))
        assert result['status'] == 'invalid_inputs'
        assert code in {i['code'] for i in result['issues']}
        assert code in {f['code'] for f in evaluate(data)['findings']}
        assert result['phase_timings']['search_seconds'] == 0
        assert 'finding' not in stages
        assert result['additions'] == result['removals'] == []


def test_full_period_reassignment_respects_rest_and_availability(h):
    flexible, first_only = h.seed['people'][:2]
    h.policy({'kind': 'min_rest', 'hours': 24})
    h.policy({'kind': 'restriction', 'weekdays': [0], 'start_time': '00:00', 'end_time': '24:00'},
             {'person_id': first_only})
    w = h.shift(h.workspace(), people=[flexible])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {pid: data['people'][pid] for pid in (flexible, first_only)}
    data['generation_options'] = {'mode': 'rebalance'}
    original = copy.deepcopy(data)
    result = generate(data, 5)
    assert data == original
    assert result['status'] == 'candidate_feasible', result
    assert result['validation']['valid']
    assert result['optimality_proven']
    assert len(result['removals']) == 1
    assert result['removals'][0]['person_id'] == flexible
    shifts = {s['id']: s for s in data['shifts']}
    for change in result['additions'] + result['removals']:
        shift = shifts[change['shift_id']]
        assert change['session_label'] == shift['type_snapshot']['name']
        assert change['service_names'] == [data['services'][sid]['name'] for sid in shift['service_ids']]
        assert change['location_name'] == data['locations'][shift['location_id']]['name']
    assigned = {r['participant']['start'][:10]: r['participant']['person_id'] for r in result['additions']}
    assert assigned == {'2026-10-04': first_only, '2026-10-05': flexible}
    before = canonical_order(copy.deepcopy(original))
    assert result['summary']['score_before'] == schedule_score(before, evaluate(before))
    after = copy.deepcopy(before)
    removed = {r['assignment_id'] for r in result['removals']}
    for shift in after['shifts']:
        shift['participants'] = [p for p in shift['participants'] if p['id'] not in removed]
        shift['participants'].extend(a['participant'] for a in result['additions'] if a['shift_id'] == shift['id'])
    assert result['summary']['score'] == schedule_score(after, evaluate(after))
    assert result['summary']['score']['score'] > result['summary']['score_before']['score']
    assert result['summary']['score']['components']['stability']['value'] is None
    data['shifts'][0]['locked'] = True
    assert generate(data, 5)['status'] == 'requirements_conflict'


def test_diagnostic_proposal_score_matches_full_rota_after_apply_with_kept_scope(h):
    typ = h.configure('assignment_types', {'name': 'Four required places', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 4, 'maximum': 4}]}})['record']['id']
    workspace = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00',
                        end='2026-10-05T12:00:00+02:00', typ=typ, people=[])['workspace']
    before = canonical_order(h.snapshot(workspace))
    selected = next(s for s in before['shifts'] if s['assignment_type_id'] == typ)
    kept = next(s for s in before['shifts'] if s['id'] != selected['id'])
    before['generation_session_ids'] = [selected['id']]
    current_score = schedule_score(before, evaluate(before))
    original = copy.deepcopy(before)

    result = generate(before, 5, diagnostic_proposal=True)
    assert before == original
    assert result['status'] == 'candidate_with_gaps'
    assert result['additions'] and not result['removals']
    assert {a['shift_id'] for a in result['additions']} == {selected['id']}
    summary = result['summary']
    assert summary['score_before'] == current_score
    assert summary['existing_assignments'] == summary['changes_kept'] == 1

    # Applying the proposal keeps the complete rota, including sessions outside the run's selection.
    after = copy.deepcopy(before)
    for shift in after['shifts']:
        shift['participants'].extend(a['participant'] for a in result['additions'] if a['shift_id'] == shift['id'])
    assert next(s for s in after['shifts'] if s['id'] == kept['id'])['participants'] == kept['participants']
    applied_score = schedule_score(after, evaluate(after))
    assert summary['score_saved'] == summary['score'] == applied_score
    assert not current_score['publishable'] and not applied_score['publishable']
    assert applied_score['score'] == 59 < applied_score['uncapped_score']
    assert summary['score_delta'] == round(applied_score['uncapped_score'] - current_score['uncapped_score'], 1) > 0


def test_valid_schedule_survives_timeout_while_improving(h, monkeypatch):
    # Desired cover makes the first objective nonempty; the advisory workload cap leaves a nonzero weighted loss.
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'day'}, severity='advisory')
    w = h.shift(h.workspace(), people=[])['workspace']
    data = h.snapshot(w)
    data['shifts'][0]['type_snapshot']['definition']['requirements'][0].update(minimum=0, target=1, maximum=1)
    original_solve = SolverControl.solve
    phases = []

    def stop_improvement(self, solver, model, tier):
        if tier is None:  # Fixed coverage choices still need their derived score values.
            return original_solve(self, solver, model, tier)
        phases.append(self.context['objective_names'][tier])
        assert model.has_objective()
        # The first search finds a schedule; improving it then runs out of time.
        return cp_model.UNKNOWN if phases[-1] == 'weighted' else original_solve(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', stop_improvement)
    result = generate(data, 5)
    assert phases[0] == 'coverage' and phases[-1] == 'weighted'
    # A timed-out weighted search retains the coverage incumbent and reports it as feasible, without an optimum.
    assert [t['name'] for t in result['objectives']] == ['coverage', 'desired_coverage', 'weighted']
    assert result['status'] == 'candidate_feasible'
    assert result['validation']['valid'] and not result['optimality_proven']
    assert result['weighted_status'] == 'FEASIBLE'
    assert all(row['proven_optimal'] for row in result['objectives'][:-1])
    assert not result['objectives'][-1]['proven_optimal'] and result['objectives'][-1]['value'] > 0
    assert len(result['additions']) == 1


@pytest.mark.parametrize('completion_status,expected', [
    (cp_model.UNKNOWN, 'needs_more_time'), (cp_model.INFEASIBLE, 'translation_error')])
def test_uncompleted_score_is_never_retained_as_a_candidate(h, monkeypatch, completion_status, expected):
    original_solve, completions = SolverControl.solve, []

    def incomplete(self, solver, model, tier):
        if tier is None:
            completions.append(tier)
            return completion_status
        return original_solve(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', incomplete)
    w = h.shift(h.workspace(), people=[])['workspace']
    data = h.snapshot(w)
    data['shifts'][0]['type_snapshot']['definition']['requirements'][0].update(minimum=0, target=1, maximum=1)
    data['generation_options'] = {'shortlist_width': 0}
    result = generate(data, 5)
    assert completions and result['status'] == expected
    assert result['weighted_status'] == 'UNKNOWN'
    assert not result['additions'] and not result['removals']


def test_solver_respects_configurable_rest_across_editing_scope(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'min_rest', 'hours': 12})
    w = h.shift(h.workspace(), start='2026-10-04T16:00:00+02:00',
                end='2026-10-05T00:00:00+02:00', people=[person])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    data['generation_session_ids'] = [data['shifts'][1]['id']]
    assert generate(data, 5)['status'] == 'requirements_conflict'
    next(p for p in data['policies'] if p['kind'] == 'min_rest')['definition']['rule']['hours'] = 8
    assert generate(data, 5)['status'] == 'candidate_feasible'


def test_rest_and_coverage_conflict_has_a_source_linked_sufficient_set(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'min_rest', 'hours': 12})
    w = h.shift(h.workspace(), start='2026-10-04T16:00:00+02:00',
                end='2026-10-05T00:00:00+02:00', people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    result = generate(data, 5)
    assert result['status'] == 'requirements_conflict'
    assert result['weighted_status'] == 'INFEASIBLE'
    proof, = result['diagnostics']
    rest = next(p for p in data['policies'] if p['kind'] == 'min_rest')
    assert proof['proof_kind'] == 'sufficient_set_with_background'
    assert proof['proven'] and not proof['minimal'] and not proof['exhaustive']
    assert {r['rule_id'] for r in proof['requirements'] if r['kind'] == 'policy'} == {rest['id']}
    assert {r['shift_id'] for r in proof['requirements'] if r['kind'] == 'duty'} == set(data['focus_ids'])
    assert proof['input_fingerprint'] == data['fingerprint']
    assert result['phase_timings']['diagnostic_seconds'] >= 0
    # Changing the configured rest requirement really makes this known case feasible.
    rest['definition']['rule']['hours'] = 8
    assert generate(data, 5)['status'] == 'candidate_feasible'


def test_unsupported_rule_is_rejected_before_search(h):
    h.policy({'kind': 'allocation_preference', 'priority': 1}, severity='advisory')
    w = h.shift(h.workspace(), people=[])['workspace']
    data = h.snapshot(w)
    next(p for p in data['policies'] if p['kind'] == 'allocation_preference')['definition']['rule']['kind'] = 'future_rule_not_translated'
    result = generate(data, 5)
    assert result['status'] == 'unsupported_rules'
    assert result['issues'][0]['field'] == 'definition.rule.kind'
    assert result['additions'] == result['removals'] == []


@pytest.mark.parametrize('stored_rule', [None, []], ids=['null', 'list'])
def test_historical_non_mapping_rule_returns_structured_solver_incompatibility(h, stored_rule):
    rule = h.policy({'kind': 'max_hours', 'hours': 60, 'window': 'week'}, severity='advisory')
    draft = h.shift(h.workspace(), people=[])['workspace']
    data = h.snapshot(draft)
    row = next(policy for policy in data['policies'] if policy['id'] == rule['id'])
    row['definition']['rule'] = stored_rule
    original = copy.deepcopy(row['definition'])

    result = generate(data, 5)
    assert result['status'] == 'unsupported_rules'
    assert result['additions'] == result['removals'] == []
    assert row['definition'] == original
    assert any(issue['code'] == 'INVALID_RULE_DEFINITION' and issue['field'].startswith('definition.rule')
               and issue['rule_id'] == rule['id'] and issue['rule_revision'] == rule['revision']
               for issue in result['issues'])
    with transaction(h.app.state.engine, write=True) as db:
        policy = db.get(m.Policy, rule['id'])
        policy.definition = {**policy.definition, 'rule': stored_rule}
        policy.revision += 1
        revision = policy.revision
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    error = h.lifecycle(draft, 'validate', status=422)['error']
    assert error['code'] == 'SOLVER_RULE_INCOMPATIBLE'
    assert any(issue['code'] == 'INVALID_RULE_DEFINITION' and issue['field'].startswith('definition.rule')
               and issue['rule_id'] == rule['id'] and issue['rule_revision'] == revision for issue in error['details'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, rule['id']).definition['rule'] == stored_rule


@pytest.mark.parametrize('setting', [
    {'share_adjustment': {'mode': 'percent', 'value': 1e-20}},
    {'share_adjustment': {'mode': 'amount', 'value': 1e-20}},
    {'share_adjustment': {'mode': 'amount', 'value': -1e-20}},
    {'tolerance_percent': 1e-20},
    {'tolerance_units': 1e-20},
], ids=['percent', 'amount', 'negative-amount', 'tolerance-percent', 'tolerance-units'])
def test_contract_valid_small_fair_share_dials_return_structured_precision_issue(h, setting):
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.solver_rules import compatibility_issues
    from .test_balance_between_people import catalogue

    workspace = h.shift(h.workspace(), people=[])['workspace']
    data = h.snapshot(workspace)
    goal = catalogue(people=h.seed['people'][:2])
    goal['department_id'] = h.seed['department_id']
    goal['definition']['rule']['lines'][0]['settings'] = {'balance_goal': setting}
    goal['definition'] = PolicyDefinition.model_validate(goal['definition']).model_dump(mode='json')
    data['policies'].append(goal)
    assert compatibility_issues(data) == []
    original = copy.deepcopy(data)
    result = generate(data, 5)
    assert result['status'] == 'invalid_inputs', result
    assert [issue['code'] for issue in result['issues']] == ['SCORE_PRECISION_UNSUPPORTED']
    assert result['additions'] == result['removals'] == []
    assert not result['optimality_proven'] and result['weighted_status'] == 'UNKNOWN'
    assert data == original


@pytest.mark.parametrize('measure', ['duties', 'reserved_hours'])
@pytest.mark.parametrize('field', ['tolerance_percent', 'tolerance_units'])
def test_small_workload_tolerances_return_structured_precision_issue(h, measure, field):
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.solver_rules import compatibility_issues

    workspace = h.shift(h.workspace(), people=[])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00',
                        end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(workspace)
    people = set(h.seed['people'][:2])
    data['people'] = {pid: person for pid, person in data['people'].items() if pid in people}
    data['memberships'] = [row for row in data['memberships'] if row['person_id'] in people]
    goal = next(p for p in data['policies'] if p['definition']['rule'].get('id') == 'fair_share')
    line = next(line for line in goal['definition']['rule']['lines']
                if line.get('settings', {}).get('balance_goal', {}).get('aim') == 'workload_spread')
    line['settings']['balance_goal'][field] = 1e-20
    goal['definition'] = PolicyDefinition.model_validate(goal['definition']).model_dump(mode='json')
    data['generation_options'] = {'balance_measure': measure}
    assert compatibility_issues(data) == []
    original = copy.deepcopy(data)
    result = generate(data, 5)
    assert result['status'] == 'invalid_inputs', result
    assert [issue['code'] for issue in result['issues']] == ['SCORE_PRECISION_UNSUPPORTED']
    assert result['additions'] == result['removals'] == []
    assert not result['optimality_proven'] and result['weighted_status'] == 'UNKNOWN'
    assert data == original


@pytest.mark.parametrize('setting', ['fairness_worst_off_emphasis', 'desired_cover_factor'])
def test_small_global_scoring_fractions_return_structured_precision_issue(h, setting):
    from packages.contracts.schemas import GenerationOptions, TypeDefinition

    workspace = h.workspace()
    for day in (4, 5, 6, 7):
        workspace = h.shift(workspace, start=f'2026-10-{day:02}T08:00:00+02:00',
                            end=f'2026-10-{day:02}T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(workspace)
    for shift in data['shifts']:
        shift['type_snapshot']['definition'] = TypeDefinition.model_validate({
            **shift['type_snapshot']['definition'],
            'requirements': [{'minimum': 1, 'target': 2, 'maximum': 2}]}).model_dump(mode='json')
    data['generation_options'] = GenerationOptions.model_validate({
        'scoring': {setting: 1e-20}}).model_dump(mode='json')
    original = copy.deepcopy(data)
    result = generate(data, 5)
    assert result['status'] == 'invalid_inputs', result
    assert [issue['code'] for issue in result['issues']] == ['SCORE_PRECISION_UNSUPPORTED']
    assert result['additions'] == result['removals'] == []
    assert not result['optimality_proven'] and result['weighted_status'] == 'UNKNOWN'
    assert data == original


def test_named_supervision_respects_scoped_supervisor_limits(h):
    trainee, supervisor = h.seed['people'][:2]
    h.command('coordinator', 'membership.create', {'person_id': trainee,
        'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Supervised FM clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}],
            'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
            'require_pairing': True}}})['record']
    w = h.shift(h.workspace(), typ=typ['id'], people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {pid: data['people'][pid] for pid in (trainee, supervisor)}
    result = generate(data, 5)
    assert result['status'] == 'candidate_feasible', result
    participant = next(r['participant'] for r in result['additions'] if r['participant']['person_id'] == trainee)
    assert participant['supervisor_person_id'] == supervisor
    assert result['validation']['valid']
    on_leave = copy.deepcopy(data)
    shift = on_leave['shifts'][0]
    on_leave['availability'].append({'id': 'supervisor-leave', 'person_id': supervisor,
        'kind': 'recorded_leave', 'start': shift['start'], 'end': shift['end']})
    assert generate(on_leave, 5)['status'] == 'requirements_conflict'
    h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'trainee_category_ids': [], 'maximum': 0},
             {'person_id': supervisor})
    preview = h.command('coordinator', 'workspace.baseline.refresh.preview', {}, w['id'], w['revision'])
    refreshed = h.command('coordinator', 'workspace.baseline.refresh.apply', {
        'expected_baseline_hash': preview['baseline']['snapshot_hash'],
        'expected_comparison_hash': preview['comparison_hash'],
        'decisions': {source: 'use_department' for source in preview['conflicts']},
        'reason': 'Refresh the draft baseline after the reviewed supervision limit change',
    }, w['id'], w['revision'])
    assert refreshed['applied'] is True
    limited = h.snapshot(refreshed['workspace'])
    limited['people'] = data['people']
    assert generate(limited, 5)['status'] == 'requirements_conflict'


@pytest.fixture
def selected_supervision_case(budget_h, request):
    from apps.worker.main import process_one
    from scripts.golden_scenarios import compile_scenario, load_pack
    from tests.test_staff_wishes import department_settings

    h = budget_h
    spec = next(spec for spec in load_pack() if spec['id'] == 'A-SUPERVISION-SPREAD-01')
    variant = getattr(request, 'param', None)
    if variant in {'zero_gap', 'pairs_only'}:
        spec['id'] += '-CURRENCY' if variant == 'zero_gap' else '-PAIR-REPLACEMENT'
        commands = {row['key']: row['payload'] for row in spec['commands']}
        if variant == 'zero_gap':
            commands['spread']['definition']['rule']['maximum_gap'] = 0
        else:
            other_trainees = {f't{i}_service' for i in range(4, 9)}
            spec['commands'] = [row for row in spec['commands'] if row['key'] not in other_trainees]
        duty = commands['duty']
        span = {'start': duty['start'], 'end': duty['end']}
        supervisors = ('$s0', '$s0', '$s1', '$s2' if variant == 'zero_gap' else '$s1')
        duty['participants'] = [
            {'person_id': pid, 'participation': 'supervisor', **span} for pid in ('$s0', '$s1', '$s2')
        ] + [
            {'person_id': f'$t{i}', 'participation': 'trainee', 'supervisor_person_id': supervisor, **span}
            for i, supervisor in enumerate(supervisors)
        ]
    compiled = compile_scenario(h.command, spec, read=h.get, committed=h.committed,
                                work=lambda: process_one(h.app.state.engine, solver_workers=1))
    me = h.get('admin', '/api/me')
    h.command('admin', 'department.settings', {
        **department_settings(h), 'generation_defaults': compiled['generation_options'],
    }, me['department']['id'], me['organisation']['revision'])
    workspace = h.refresh_draft_baseline(h.detail(compiled['workspace'])['workspace'])
    return h, workspace, compiled['ids']


def test_compiled_supervision_spread_checks_selected_pairs_and_capacity_variants(selected_supervision_case):
    from tests.golden_checks import place

    h, workspace, ids = selected_supervision_case
    sid, rule_id = ids['duty'], ids['spread']
    supervisors = [ids[f's{i}'] for i in range(3)]
    trainees = [ids[f't{i}'] for i in range(9)]
    good = dict(zip([*trainees[:3], trainees[8]],
                    [supervisors[0], supervisors[0], supervisors[1], supervisors[2]], strict=True))
    skewed = dict(zip(trainees[:4], [supervisors[0]] * 2 + [supervisors[1]] * 2, strict=True))
    rank = ids['relief_rank']
    cases = {
        'oversubscribed pool': None,
        'non-uniform rank eligibility': {'mode': 'allowed_ranks', 'trainee_category_ids': [rank]},
        'uneven capacity': {'mode': 'capacity', 'trainee_category_ids': [], 'maximum': 1},
        'variable capacity': {'mode': 'capacity', 'trainee_category_ids': [], 'maximum': 0,
                              'overflow_maximum': 1, 'overflow_category_ids': [rank]},
    }
    baseline = h.snapshot(workspace)
    for case, limit in cases.items():
        data = copy.deepcopy(baseline)
        if limit:
            spread = next(p for p in data['policies'] if p['id'] == rule_id)
            definition = {**spread['definition'], 'scope': {**spread['definition']['scope'],
                                                            'person_id': supervisors[2]},
                          'rule': {'kind': 'supervision_limit', **limit}}
            data['policies'].append({**spread, 'id': str(uuid4()), 'kind': 'supervision_limit',
                                     'definition': definition})
        original = copy.deepcopy(data)
        compiled = []
        assert generate(data, 5, feasibility_only=True, _on_model=compiled.append)['status'] == 'model_ready', case
        assert data == original, case
        [model] = compiled
        names = {var.name: index for index, var in enumerate(model.proto.variables)}
        for pairs, expected in [(skewed, cp_model.INFEASIBLE), (good, cp_model.OPTIMAL)]:
            pinned = model.clone()
            for trainee, supervisor in pairs.items():
                var = pinned.get_bool_var_from_proto_index(names[f'pair:{sid}:{trainee}:{supervisor}'])
                pinned.add(var == 1)
            solver = cp_model.CpSolver()
            solver.parameters.num_workers = 1
            assert solver.solve(pinned) == expected, (case, pairs)

            candidate = copy.deepcopy(data)
            place(candidate, sid, [{'person_id': pid, 'participation': 'supervisor'} for pid in supervisors] +
                  [{'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': supervisor}
                   for pid, supervisor in pairs.items()])
            validation = evaluate(candidate)
            assert validation['valid'] == (expected == cp_model.OPTIMAL), (case, validation)
            assert any(r['code'] == 'SUPERVISION_LEVEL' and r['rule_id'] == rule_id and r['severity'] == 'error'
                       for r in finding_observations(validation)) == (expected == cp_model.INFEASIBLE), case

    # Cap the potential pool at the selected four, so the old proof reaches its impossible-gap skip.
    impossible = copy.deepcopy(baseline)
    impossible['people'] = {pid: person for pid, person in impossible['people'].items()
                            if pid in set(supervisors) | good.keys()}
    policy = next(p for p in impossible['policies'] if p['id'] == rule_id)
    policy['definition']['rule']['maximum_gap'] = 0
    compiled = []
    assert generate(impossible, 5, feasibility_only=True, _on_model=compiled.append)['status'] == 'model_ready'
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    assert solver.solve(compiled[0]) == cp_model.INFEASIBLE
    result = generate(impossible, 5)
    assert result['status'] == 'requirements_conflict' and result['solver_status'] == 'INFEASIBLE', result
    assert any(ref.get('rule_id') == rule_id for ref in result['conflict']['requirements']), result

    for count, expected in ((2, 'candidate_feasible'), (4, 'requirements_conflict')):
        data = copy.deepcopy(baseline)
        place(data, sid, [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}
                          for pid in supervisors] +
              [{'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': skewed[pid], 'fixed': True}
               for pid in trainees[:count]])
        result = generate(data, 5)
        assert result['status'] == expected, result
        if expected == 'requirements_conflict':
            assert result['solver_status'] == 'INFEASIBLE', result
            assert any(ref.get('rule_id') == rule_id for ref in result['conflict']['requirements']), result
        else:
            assert result['validation']['valid'], result


@pytest.fixture(scope='session')
def spread_mode_case(golden_case):
    return golden_case('A-SPREAD-01', lambda data, ids, spec: (data, ids))


@pytest.mark.parametrize('rule_key,other_rule_key,skewed_loads,wider_gap', [
    ('spread', 'weekly', (3, 0), 3),
    ('weekly', 'spread', (2, 2), 2),
], ids=['session', 'calendar_week'])
def test_spread_evenly_mode_changes_match_solver_feasibility(
        spread_mode_case, rule_key, other_rule_key, skewed_loads, wider_gap):
    from packages.contracts.schemas import SpreadEvenly
    from packages.domain.rule_lines import weakens_safety_rules
    from tests.golden_checks import disabled, place
    from tests.golden_safety import policy

    baseline, ids = spread_mode_case
    baseline = disabled(baseline, ids[other_rule_key])
    current = policy(baseline, ids[rule_key])
    supervisors = [ids['p0'], ids['p1']]
    trainees = [ids[key] for key in ('p2', 'p3', 'p4')]

    def check_mode(mode, gap, allows_skew):
        definition = current['definition']
        rule = SpreadEvenly.model_validate({**definition['rule'], 'mode': mode, 'maximum_gap': gap})
        replacement = {**current, 'definition': {**definition, 'rule': rule.model_dump(mode='json')}}
        # Counts are for the first supervisor on each duty. (2, 1) passes both scopes,
        # (2, 2) exceeds the weekly gap of one, and (3, 0) exceeds the session gap of one.
        for loads, feasible in [((2, 1), True), (skewed_loads, allows_skew)]:
            trial = copy.deepcopy(baseline)
            trial['policies'] = [replacement if p['id'] == current['id'] else p for p in trial['policies']]
            for duty_key, first_load in zip(('one', 'two'), loads, strict=True):
                pairs = [supervisors[0]] * first_load + [supervisors[1]] * (len(trainees) - first_load)
                place(trial, ids[duty_key], [
                    *({'person_id': pid, 'participation': 'supervisor', 'fixed': True} for pid in supervisors),
                    *({'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': supervisor, 'fixed': True}
                      for pid, supervisor in zip(trainees, pairs, strict=True)),
                ])
            original = copy.deepcopy(trial)
            result = generate(trial, 5, workers=1, feasibility_only=True)
            assert result['solver_status'] == ('FEASIBLE' if feasible else 'INFEASIBLE'), (mode, gap, loads, result)
            assert evaluate(trial)['valid'] is feasible, (mode, gap, loads)
            assert trial == original
        return replacement

    levelled = check_mode('levelled', 1, False)
    same_gap = check_mode('maximum_gap', 1, False)
    wider = check_mode('maximum_gap', wider_gap, True)
    assert not weakens_safety_rules([levelled], [same_gap])
    assert not weakens_safety_rules([same_gap], [levelled])
    assert weakens_safety_rules([levelled], [wider])
    assert not weakens_safety_rules([wider], [levelled])


@pytest.mark.parametrize('selected_supervision_case', ['zero_gap'], indirect=True)
@pytest.mark.parametrize('action,role,status,code', [
    ('submit', 'coordinator', 422, 'VALIDATION_FAILED'),
    ('approve', 'approver', 409, 'STALE_INPUTS'),
])
def test_unchanged_rota_cannot_reuse_a_warning_only_mandatory_spread_check(
        selected_supervision_case, monkeypatch, action, role, status, code):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services import planning
    from apps.api.snapshots import domain_snapshot
    from packages.domain import solver_rules, validation

    h, workspace, ids = selected_supervision_case

    def spread_finding(checked):
        [finding] = [row for row in finding_observations(checked)
                     if row['rule_id'] == ids['spread'] and row['code'] == 'SUPERVISION_LEVEL']
        return finding

    def legacy_evaluate(data, **kwargs):
        # Before the fix an unavoidable gap produced the same warning as the advisory path.
        policies = [{**p, 'definition': {**p['definition'], 'severity': 'advisory'}} if p['id'] == ids['spread'] else p
                    for p in data['policies']]
        return evaluate({**data, 'policies': policies}, **kwargs)

    with monkeypatch.context() as legacy:
        legacy.setattr(validation, 'ENGINE_VERSION', 'manual-core-55')
        legacy.setattr(solver_rules, 'COMPILER_VERSION', 'cp-sat-44')
        legacy.setattr(planning, 'evaluate', legacy_evaluate)
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Workspace, workspace['id'])
            planning.revalidate(db, row, current_mandatory=True)
        if action == 'approve':
            workspace = h.lifecycle(workspace, 'submit')['workspace']
        with transaction(h.app.state.engine) as db:
            row = db.get(m.Workspace, workspace['id'])
            old_inputs = domain_snapshot(db, row, current_mandatory=True)
            old = row.validation
            assert planning.complete_check(old, old_inputs, old_inputs['department']['generation_defaults'])
            if action == 'approve':
                assert row.submitted_fingerprint == old['fingerprint']
        assert old['valid'] and old['error_count'] == 0
        warning = spread_finding(old)
        assert warning['severity'] == 'warning' and warning['detail']['reason'] == 'unavoidable_gap'
        assert sorted(warning['detail']['actual'].values()) == [1, 1, 2]

    with transaction(h.app.state.engine) as db:
        current = domain_snapshot(db, db.get(m.Workspace, workspace['id']), current_mandatory=True)
    before = old['input_manifest']['components']
    after = current['input_manifest']['components']
    assert {key for key in before if before[key] != after[key]} == {'toolchain'}
    assert old['fingerprint'] != current['fingerprint']
    checks = []

    def record_evaluation(data, **kwargs):
        checked = evaluate(data, **kwargs)
        checks.append(checked)
        return checked

    monkeypatch.setattr(planning, 'evaluate', record_evaluation)
    refused = h.lifecycle(workspace, action, role, status=status)
    assert refused['error']['code'] == code
    [fresh] = checks
    assert fresh['engine_version'] != old['engine_version']
    assert not fresh['valid'] and spread_finding(fresh)['severity'] == 'error'
    if action == 'submit':
        assert spread_finding(refused['error']['details'])['severity'] == 'error'
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        assert row.status == ('draft' if action == 'submit' else 'submitted')
        assert row.validation == old


def test_generation_api_balances_selected_supervision_despite_skewing_preferences(selected_supervision_case):
    h, workspace, ids = selected_supervision_case
    job = h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'], 'kind': 'generation',
    }, workspace['id'], workspace['revision'])['job']
    assert h.process_jobs(solver_workers=1)
    finished = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert finished['status'] == 'succeeded', finished
    result = finished['result']
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
    if result['solver_status'] == 'FEASIBLE':
        assert not result['optimality_proven']
    additions = [row['participant'] for row in result['additions'] if row['shift_id'] == ids['duty']]
    supervisors = {ids[f's{i}'] for i in range(3)}
    assert {p['person_id'] for p in additions if p['participation'] == 'supervisor'} == supervisors
    pairs = [p['supervisor_person_id'] for p in additions if p['participation'] == 'trainee']
    assert len(pairs) == 4 and set(pairs) == supervisors
    assert sorted(pairs.count(pid) for pid in supervisors) == [1, 1, 2]


def stop_before_completion_callback(control, solver, model, tier):
    from packages.domain.solver_control import StopGraceExpired

    assert tier is None and control.stopped
    raise StopGraceExpired()


@pytest.mark.parametrize('selected_supervision_case', ['empty', 'pairs_only'], indirect=True)
@pytest.mark.parametrize('ending', ['stop_provisional', 'stop_confirmed', 'lease'])
def test_recovered_native_incumbent_applies_balanced_supervisor_pairs(selected_supervision_case, monkeypatch, ending):
    from threading import Event
    from apps.api.services import jobs
    from apps.worker import main as worker
    from packages.domain import cp_sat
    from packages.domain.proposal_reconciliation import overlay
    from packages.domain.solver_control import StopGraceExpired
    from tests.test_generation_population import apply, create, scope
    from tests.test_solver_diagnostic_continuation import generation_views

    h, workspace, ids = selected_supervision_case
    engine = h.app.state.engine
    before = h.snapshot(workspace)
    original = next(shift['participants'] for shift in before['shifts'] if shift['id'] == ids['duty'])
    supervisors = {ids[f's{i}'] for i in range(3)}
    if original:
        assert sorted(sum(p.get('supervisor_person_id') == pid for p in original) for pid in supervisors) == [0, 2, 2]
        assert any(f['code'] == 'SUPERVISION_LEVEL' and f['severity'] == 'error'
                   for f in finding_observations(evaluate(before)))
    trainees = [ids[f't{i}'] for i in range(4)]
    job = create(h, workspace, scope('person_ids', *sorted(supervisors), *trainees, protection='rebalance_selected'))
    incumbents = []
    solve = SolverControl.solve
    flushed = Event()
    checkpoint_job = worker.checkpoint_job

    def track_checkpoint(db, claim, state, **kwargs):
        alive = checkpoint_job(db, claim, state, **kwargs)
        if alive and state.get('provisional') is False and (state.get('result') or {}).get('checkpointed'):
            flushed.set()
        return alive

    def run(snapshot, *, checkpoint, **kwargs):
        def capture(state):
            result = state.get('result') or {}
            if result.get('checkpointed'):
                incumbents.append(copy.deepcopy(result))
            checkpoint(state)
            if (ending == 'lease' and kwargs.get('resume_state') is None
                    and result.get('checkpointed') and state.get('provisional') is False):
                assert flushed.wait(5)
                raise SystemExit('Interrupted after checkpoint heartbeat')

        return generate(snapshot, 3, deterministic=True, checkpoint=capture, **kwargs)

    first_pairs = ('s0', 's0', 's1', 's2')
    second_pairs = ('s1', 's0', 's0', 's2')

    def stop_before_translation(snapshot, budget, workers, control, *args, **prepared):
        model = prepared['model']
        names = {var.name: index for index, var in enumerate(model.proto.variables)}

        def search_pairs(assignment, *, provisional):
            pinned = model.clone()
            if provisional:
                for index in range(prepared['score_constraint_start'], prepared['score_constraint_end']):
                    row = pinned.proto.constraints[index]
                    row.copy_from(type(row)())
            for trainee, supervisor in zip(trainees, assignment, strict=True):
                variable = pinned.get_bool_var_from_proto_index(names[f"pair:{ids['duty']}:{trainee}:{ids[supervisor]}"])
                pinned.add(variable == 1)
            solver = cp_model.CpSolver()
            solver.parameters.num_workers = 1
            control.checkpoint_provisional = provisional
            assert solve(control, solver, pinned, 0) in (cp_model.FEASIBLE, cp_model.OPTIMAL)

        search_pairs(first_pairs, provisional=False)
        search_pairs(second_pairs, provisional=True)
        assert len(incumbents) == 1  # Both native solutions arrived inside one periodic checkpoint interval.
        if ending == 'stop_confirmed':
            search_pairs(second_pairs, provisional=False)
        control.stopped = True
        control.mark_stop('operator_stop')
        raise StopGraceExpired()

    monkeypatch.setattr(cp_sat, 'generate', run)
    if ending == 'lease':
        from tests.test_autoschedule_budget_worker import expire
        from apps.api.db import retry_write

        monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
        monkeypatch.setattr(worker, 'checkpoint_job', track_checkpoint)
        with pytest.raises(SystemExit, match='checkpoint heartbeat'):
            h.process_jobs(solver_workers=1)
        h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep the confirmed schedule'}, job['id'])
        retry_write(engine, lambda db: expire(db, job['id']))

        monkeypatch.setattr(SolverControl, 'solve', stop_before_completion_callback)
        assert h.process_jobs(solver_workers=1)
    else:
        monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', 60)
        monkeypatch.setattr(cp_sat, '_search', stop_before_translation)
        assert h.process_jobs(solver_workers=1)
        assert len(incumbents) == 2 and incumbents[0]['checkpoint_assignments'] == incumbents[1]['checkpoint_assignments']
        assert incumbents[0]['additions'] != incumbents[1]['additions']
    for view in generation_views(h, workspace['id'], job['id']):
        assert view['status'] == 'succeeded'
        assert view['solver_status'] == ('UNKNOWN' if ending == 'lease' else 'FEASIBLE')
        assert view['result']['score_completed'] is False and view['result'].get('score') is None
        assert view['currency'] == 'current' and view['result_stale'] is False
        assert 'checkpoint_assignments' not in view['result']
    h.get('approver', f"/api/jobs/{job['id']}/status", status=403)
    h.command('approver', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
        'reason': 'Apply reviewed proposal'}, revision=workspace['revision'], status=403)
    finished = h.get('coordinator', f"/api/jobs/{job['id']}?full=true")['job']
    result = finished['result']
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    assert result['checkpointed'] and not result['optimality_proven'] and not result['score_completed']
    assert result['stop_reason'] == 'operator_stop'
    assert 'checkpoint_assignments' not in result
    after = overlay(before, result, range(len(result['additions'])), range(len(result['removals'])), transient=True)
    proposed = next(shift['participants'] for shift in after['shifts'] if shift['id'] == ids['duty'])
    pairs = [p['supervisor_person_id'] for p in proposed if p['participation'] == 'trainee']
    assert len(pairs) == 4 and set(pairs) == supervisors
    assert sorted(pairs.count(pid) for pid in supervisors) == [1, 1, 2]
    named = {p['person_id']: p['supervisor_person_id'] for p in proposed if p['participation'] == 'trainee'}
    if ending != 'lease':
        expected_pairs = second_pairs if ending == 'stop_confirmed' else first_pairs
        assert named == dict(zip(trainees, (ids[s] for s in expected_pairs), strict=True))
    if original:
        assert {p['person_id'] for p in proposed} == {p['person_id'] for p in original}
        assert {r['person_id'] for r in result['removals']} == {
            row['participant']['person_id'] for row in result['additions']}
        assert result['removals']
    with monkeypatch.context() as stale:
        stale.setattr(jobs, 'catalogue_proof_identity', lambda: {'source_digest': 'changed'})
        assert apply(h, workspace, job, status=409)['error']['code'] == 'STALE_SCHEDULER'
        refused = h.command('coordinator', 'job.continue', {'reason': 'Continue checkpoint search'},
                            job['id'], status=409)
        assert refused['error']['code'] == 'STALE_SCHEDULER'
        unchanged = next(shift['participants'] for shift in h.snapshot(workspace)['shifts'] if shift['id'] == ids['duty'])
        assert unchanged == original
    applied = apply(h, workspace, job)['workspace']
    assignments = next(shift['participants'] for shift in h.detail(applied['id'])['shifts'] if shift['id'] == ids['duty'])
    assert {p['person_id']: p['supervisor_person_id'] for p in assignments if p['participation'] == 'trainee'} == named


def test_fixed_clinician_with_verified_grant_can_be_named_supervisor(h):
    trainee, clinician = h.seed['people'][:2]
    h.command('coordinator', 'membership.create', {'person_id': trainee,
        'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Fixed supervised FM clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}],
            'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
                'require_pairing': True}}})['record']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    workspace = h.workspace()
    result = h.shift(workspace, typ=typ['id'], people=[{'person_id': clinician,
        'start': start, 'end': end, 'participation': 'staff', 'fixed': True}])
    data = h.snapshot(result['workspace'])
    data['people'] = {pid: data['people'][pid] for pid in (trainee, clinician)}
    planned = generate(data, 5)
    assert planned['status'] == 'candidate_feasible', planned
    assert next(a['participant'] for a in planned['additions'] if a['participant']['person_id'] == trainee)['supervisor_person_id'] == clinician
    assert planned['validation']['valid']
    without_grant = copy.deepcopy(data)
    without_grant['grants'] = [g for g in data['grants'] if g['person_id'] != clinician]
    assert generate(without_grant, 5)['status'] == 'requirements_conflict'


@pytest.mark.parametrize('gap', [False, True])
def test_overnight_supervision_respects_consecutive_grants(h, gap):
    trainee, supervisor = h.seed['people'][:2]
    h.command('coordinator', 'membership.create', {'person_id': trainee,
        'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'UCC overnight supervision', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}],
            'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
            'require_pairing': True}}})['record']
    w = h.shift(h.workspace(), typ=typ['id'], people=[], start='2026-10-04T20:00:00+02:00', end='2026-10-05T04:00:00+02:00')['workspace']
    data = h.snapshot(w)
    data['people'] = {pid: data['people'][pid] for pid in (trainee, supervisor)}
    grant = next(g for g in data['grants'] if g['person_id'] == supervisor and g['capability_id'] == h.seed['supervisor_capability'])
    data['grants'].remove(grant)
    data['grants'].extend([{**grant, 'id': 'before-midnight', 'ends_on': '2026-10-05'},
                          {**grant, 'id': 'after-midnight', 'starts_on': '2026-10-06' if gap else '2026-10-05'}])
    witness = copy.deepcopy(data)
    shift = witness['shifts'][0]
    shift['participants'] = [{'id': pid, 'person_id': pid, 'shift_id': shift['id'], 'start': shift['start'],
        'end': shift['end'], 'participation': role, 'overtime': False, 'revision': 1,
        'supervisor_person_id': supervisor if pid == trainee else None}
        for pid, role in ((trainee, 'trainee'), (supervisor, 'supervisor'))]
    assert evaluate(witness)['valid'] is not gap
    result = generate(data, 5)
    assert result['status'] == ('requirements_conflict' if gap else 'candidate_feasible')


@pytest.mark.parametrize('collection', ['programmes', 'cohorts', 'rotation_types'])
def test_overnight_solver_splits_coverage_at_current_definition_dates(h, collection):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain.cp_sat import _prepare
    from packages.domain.solver_control import SolverControl

    out = h.shift(h.workspace(), people=[], start='2026-10-04T20:00:00+02:00', end='2026-10-05T04:00:00+02:00')
    data = h.snapshot(out['workspace'])
    data['policies'] = []  # Other rule clocks may independently cut the duty at midnight.
    data['_current_safety_scope_inputs'] = {collection: {'definition': {'starts_on': '2026-10-05'}}}
    prepared = _prepare(data, 3, 1, SolverControl(), GenerationOptions(), False, False)
    assert [row[0] for row in prepared['live_coverage']] == [out['shift_id']] * 2


@pytest.mark.parametrize('named', [False, True])
@pytest.mark.parametrize('unrelated_rule', [False, True, 'preference', 'advisory_quota', 'mandatory_quota', 'limit'])
def test_split_overnight_authority_does_not_invent_full_duty_pairing(h, named, unrelated_rule):
    import uuid
    trainee, supervisor = h.seed['people'][:2]
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'UCC overnight handover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 3, 'maximum': 3}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': named}}})['record']
    if unrelated_rule == 'preference':
        h.policy({'kind': 'allocation_preference', 'priority': 50, 'supervisor_ids': [supervisor]},
                 {'person_id': trainee}, severity='advisory')
    elif unrelated_rule in ('advisory_quota', 'mandatory_quota'):
        h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'supervisor'},
                 {'person_id': trainee}, severity='advisory' if unrelated_rule == 'advisory_quota' else 'mandatory')
    draft = h.workspace()
    w = h.shift(draft, typ=typ['id'], people=[], start='2026-10-04T20:00:00+02:00', end='2026-10-05T04:00:00+02:00')['workspace']
    data = h.snapshot(w)
    if unrelated_rule == 'limit':
        h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'trainee_category_ids': [], 'maximum': 1},
                 {'person_id': supervisor})
        data = h.snapshot(w)
    elif unrelated_rule:
        h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'trainee_category_ids': [], 'maximum': 0},
                 {'weekdays': [2]})  # Wednesday rule cannot constrain Sunday/Monday UCC.
        data = h.snapshot(w)
    covering = str(uuid.uuid4())
    data['people'] = {pid: data['people'][pid] for pid in (trainee, supervisor)}
    data['people'][covering] = {**data['people'][supervisor], 'id': covering}
    for key in ('memberships', 'eligibilities'):
        data[key].extend({**row, 'id': str(uuid.uuid4()), 'person_id': covering} for row in list(data[key]) if row['person_id'] == supervisor)
    grant = next(g for g in data['grants'] if g['person_id'] == supervisor and g['capability_id'] == h.seed['supervisor_capability'])
    data['grants'].remove(grant)
    data['grants'].extend([{**grant, 'id': 'before-midnight', 'ends_on': '2026-10-05'},
                          {**grant, 'id': 'after-midnight', 'person_id': covering, 'starts_on': '2026-10-05'}])
    witness = copy.deepcopy(data)
    shift = witness['shifts'][0]
    shift['participants'] = [{'id': pid, 'person_id': pid, 'shift_id': shift['id'], 'start': shift['start'], 'end': shift['end'],
        'participation': 'trainee' if pid == trainee else 'supervisor', 'overtime': False, 'revision': 1,
        'supervisor_person_id': supervisor if named and pid == trainee else None} for pid in (trainee, supervisor, covering)]
    required = named or unrelated_rule in ('mandatory_quota', 'limit')
    assert evaluate(witness)['valid'] is not required
    assert generate(data, 5)['status'] == ('requirements_conflict' if required else 'candidate_feasible')


def test_scoped_cover_and_overflow_use_distinct_configured_people(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'person_id': person})
    h.policy({'kind': 'maximum_participants', 'maximum': 0, 'overflow_maximum': 1,
              'overflow_category_ids': [h.seed['category']]})
    typ = h.configure('assignment_types', {'name': 'FM configured cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': []}})['record']
    w = h.shift(h.workspace(), typ=typ['id'], people=[])['workspace']
    result = generate(h.snapshot(w), 5)
    assert result['status'] == 'candidate_feasible', result
    assert [a['participant']['person_id'] for a in result['additions']] == [person]
    assert any(f['code'] == 'CAPACITY_OVERFLOW' for f in result['validation']['findings'])


def test_distinct_capabilities_cannot_be_filled_by_one_person(h):
    typ = h.configure('assignment_types', {'name': 'Distinct clinical authority', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'distinct_capability_seats': True,
            'capabilities': [{'capability_id': h.seed['capability'], 'minimum': 1},
                             {'capability_id': h.seed['supervisor_capability'], 'minimum': 1}]}]}})['record']
    w = h.shift(h.workspace(), typ=typ['id'], people=[])['workspace']
    data = h.snapshot(w)
    first = h.seed['people'][0]
    data['people'] = {first: data['people'][first]}
    assert generate(data, 5)['status'] == 'requirements_conflict'
    assert generate(h.snapshot(w), 5)['status'] == 'candidate_feasible'


def test_soft_rest_never_weakens_a_mandatory_rest_rule(h):
    person = h.seed['people'][0]
    h.stored_advisory_safety({'kind': 'min_rest', 'hours': 24})
    w = h.shift(h.workspace(), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    # Safety kinds are always mandatory, including a stored advisory minimum rest.
    assert generate(data, 5)['status'] == 'requirements_conflict'
    next(p for p in data['policies'] if p['kind'] == 'min_rest')['definition']['severity'] = 'mandatory'
    assert generate(data, 5)['status'] == 'requirements_conflict'


@pytest.mark.parametrize('window', ['day', 'week', 'rolling'])
@pytest.mark.parametrize('kind', ['max_hours', 'max_duties'])
def test_workload_limits_cover_both_fm_clinics_and_configured_windows(h, window, kind):
    rule = {'kind': kind, 'window': window, **({'hours': 4} if kind == 'max_hours' else {'maximum': 1})}
    if window == 'rolling':
        rule['window_days'] = 1
    h.policy(rule)
    w = h.shift(h.workspace(), people=[])['workspace']
    w = h.shift(w, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    person = h.seed['people'][0]
    data['people'] = {person: data['people'][person]}
    assert generate(data, 5)['status'] == 'requirements_conflict'
    next(p for p in data['policies'] if p['kind'] == kind)['definition']['rule'].update({'hours': 8} if kind == 'max_hours' else {'maximum': 2})
    result = generate(data, 5)
    assert result['status'] == 'candidate_feasible', result
    assert len(result['additions']) == 2
    assert result['validation']['valid']


@pytest.mark.parametrize('metric,amount', [('duties', 1), ('session_units', 2), ('scheduled_hours', 4),
    ('reserved_hours', 4), ('workload_credit', 6), ('training_credit', 2)])
def test_quota_metrics_use_shared_assignment_attribution(h, metric, amount):
    person = h.seed['people'][0]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': metric, 'comparison': 'minimum', 'amount': amount}, {'person_id': person})
    typ = h.configure('assignment_types', {'name': 'FM clinic credits', 'starts_on': '2020-01-01',
        'definition': {'requirements': [], 'session_units': 2, 'workload_credit_per_hour': 1.5,
                       'training_credit_per_hour': .5}})['record']
    w = h.shift(h.workspace(), typ=typ['id'], people=[])['workspace']
    data = h.snapshot(w)
    result = generate(data, 5)
    assert result['status'] == 'candidate_feasible', result
    assert [r['participant']['person_id'] for r in result['additions']] == [person]
    row = result['validation']['quota_report']['rows'][0]
    assert row['actual'] == row['amount'] == amount
    data['quota_context']['complete'] = False
    invalid = generate(data, 5)
    assert invalid['status'] == 'invalid_inputs'
    assert invalid['issues'][0]['code'] == 'QUOTA_CONTEXT_MISSING'


def test_next_day_prohibition_is_separate_from_elapsed_rest(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'forbidden_transition', 'from_type_ids': [h.seed['type']], 'to_type_ids': [h.seed['type']]})
    w = h.shift(h.workspace(), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T16:00:00+02:00', end='2026-10-05T20:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    assert generate(data, 5)['status'] == 'requirements_conflict'  # 28 hours rest still prohibits this next-day pair.
    next(p for p in data['policies'] if p['kind'] == 'forbidden_transition')['definition']['severity'] = 'advisory'
    # Safety kinds are always mandatory, including a stored advisory next-day combination.
    result = generate(data, 5)
    assert result['status'] == 'requirements_conflict'


def test_consecutive_days_include_protected_history_and_exact_exception_window(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'max_consecutive_days', 'maximum': 2}, exception=True)
    w = h.workspace()
    for day in (4, 5, 6):
        w = h.shift(w, start=f'2026-10-{day:02}T08:00:00+02:00', end=f'2026-10-{day:02}T12:00:00+02:00',
                    people=[person] if day < 6 else [])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    data['generation_session_ids'] = [data['shifts'][-1]['id']]
    assert generate(data, 5)['status'] == 'requirements_conflict'
    policy = next(p for p in data['policies'] if p['kind'] == 'max_consecutive_days')
    data['exceptions'].append({'id': 'test-exception', 'status': 'approved', 'policy_id': policy['id'],
        'policy_revision': policy['revision'], 'person_id': person, 'starts_on': '2026-10-04', 'ends_on': '2026-10-07'})
    assert generate(data, 5)['status'] == 'candidate_feasible'
    data['exceptions'][0]['starts_on'] = '2026-10-05'
    assert generate(data, 5)['status'] == 'requirements_conflict'


def test_travel_buffer_respects_locations_and_exact_threshold(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'travel_buffer', 'from_location_id': h.seed['locations'][0],
              'to_location_id': h.seed['locations'][1], 'minutes': 61})
    w = h.shift(h.workspace(), people=[])['workspace']
    w = h.shift(w, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00', location=1, people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    assert generate(data, 5)['status'] == 'requirements_conflict'
    next(p for p in data['policies'] if p['kind'] == 'travel_buffer')['definition']['rule']['minutes'] = 60
    assert generate(data, 5)['status'] == 'candidate_feasible'


def test_weekend_limit_counts_configured_weekends_and_overtime_condition(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 4, 'weekend_days': 2})
    w = h.workspace(start='2026-10-01', end='2026-10-15')
    for day in (2, 9):
        w = h.shift(w, start=f'2026-10-{day:02}T08:00:00+02:00', end=f'2026-10-{day:02}T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    assert generate(data, 5)['status'] == 'requirements_conflict'
    weekend = next(p for p in data['policies'] if p['kind'] == 'max_consecutive_weekends')['definition']['rule']
    weekend['overtime_only'] = True
    assert generate(data, 5)['status'] == 'candidate_feasible'
    weekend.update(overtime_only=False, weekend_start=5)
    assert generate(data, 5)['status'] == 'candidate_feasible'


def test_overtime_is_permitted_for_whole_duties_and_never_bypasses_rest(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'max_hours', 'hours': 4, 'window': 'week', 'include_overtime': False})
    cap = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': 'duties', 'comparison': 'maximum', 'amount': 1, 'overtime': 'only'}, {'person_id': person})
    # Non-safety scheduling inputs are frozen when the draft is created; the
    # minimum-rest safety rule below is deliberately added after the draft.
    overtime = h.policy({'kind': 'allocation_overtime', 'required_policy_ids': [cap['id']]},
                        {'person_id': person}, severity='advisory')
    w = h.shift(h.workspace(), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    without_overtime = copy.deepcopy(data)
    without_overtime['policies'] = [p for p in without_overtime['policies'] if p['id'] != overtime['id']]
    assert generate(without_overtime, 5)['status'] == 'requirements_conflict'
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    result = generate(data, 5)
    assert result['status'] == 'candidate_feasible', result
    assert sum(a['participant']['overtime'] for a in result['additions']) == 1
    incomplete = copy.deepcopy(data)
    next(p for p in incomplete['policies'] if p['kind'] == 'allocation_overtime')['definition']['scope']['end_time'] = '09:00'
    assert generate(incomplete, 5)['status'] == 'requirements_conflict'
    h.policy({'kind': 'min_rest', 'hours': 24})
    restricted = h.snapshot(w)
    restricted['people'] = data['people']
    result = generate(restricted, 5)
    assert result['status'] == 'requirements_conflict', result


@pytest.mark.parametrize('relationship', ['any', 'mentor'])
def test_cp_sat_prefers_configured_supervisors_without_granting_authority(h, monkeypatch, relationship):
    from . import test_generation_department as existing
    monkeypatch.setattr(existing, 'generate', generate)
    existing.test_named_supervisor_preference_guides_pairing_without_granting_authority(h, relationship)


def test_person_preference_never_overrides_recorded_leave(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_preference', 'priority': 50}, {'person_id': person}, severity='advisory')
    w = h.shift(h.workspace(), people=[])['workspace']
    data = h.snapshot(w)
    assert [r['participant']['person_id'] for r in generate(data, 5)['additions']] == [person]
    shift = data['shifts'][0]
    data['availability'].append({'id': 'test-leave', 'person_id': person, 'kind': 'recorded_leave',
                                 'start': shift['start'], 'end': shift['end']})
    result = generate(data, 5)
    assert result['status'] == 'candidate_feasible'
    assert all(r['participant']['person_id'] != person for r in result['additions'])


def test_configured_duty_balancing_distributes_work(h):
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'balance_by': 'duties', 'balance_weight': 2}, severity='advisory')
    w = h.shift(h.workspace(), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    result = generate(h.snapshot(w), 5)
    assert result['status'] == 'candidate_feasible'
    assert len({r['participant']['person_id'] for r in result['additions']}) == 2


def test_prepared_restrictions_preserve_complete_candidate_evidence(h, monkeypatch):
    from packages.domain import cp_sat
    from packages.domain.candidate_evidence import candidate_evidence
    h.policy({'kind': 'restriction', 'weekdays': list(range(7)), 'start_time': '00:00', 'end_time': '24:00'},
             {'person_id': h.seed['people'][0]})
    h.policy({'kind': 'restriction', 'weekdays': list(range(7)), 'start_time': '00:00', 'end_time': '24:00'},
             {'service_id': h.seed['services'][1]})
    h.policy({'kind': 'restriction', 'weekdays': list(range(7)), 'start_time': '16:00', 'end_time': '20:00'})
    w = h.shift(h.workspace(), people=[])['workspace']
    snapshot = h.snapshot(w)
    def checked(data, pid, shift):
        actual = candidate_evidence(data, pid, shift)
        assert actual == candidate_evidence(snapshot, pid, shift)
        return actual
    monkeypatch.setattr(cp_sat, 'candidate_evidence', checked)
    assert generate(snapshot, 5)['status'] == 'candidate_feasible'


@pytest.mark.parametrize('amount', [1, 2])
@pytest.mark.parametrize('advisory', [False, True])
def test_diagnostic_proposal_keeps_mandatory_minimum_with_unrelated_staffing_gap(h, amount, advisory):
    person = h.seed['people'][0]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'metric': 'duties', 'comparison': 'minimum', 'amount': amount}, {'person_id': person})
    h.policy({'kind': 'restriction', 'weekdays': [0]})
    if advisory:
        h.policy({'kind': 'max_duties', 'maximum': 10, 'window': 'week'}, severity='advisory')
    optional = h.configure('assignment_types', {'name': 'Optional quota duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [] if amount == 1 else [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    workspace = h.shift(h.workspace(), typ=optional, people=[])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00',
                        end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    before = canonical_order(h.snapshot(workspace))
    before['people'] = {person: before['people'][person]}
    assert generate(before, 5)['status'] == 'requirements_conflict'

    result = generate(before, 5, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps'
    assert [(a['shift_id'], a['participant']['person_id']) for a in result['additions']] == [
        (next(s['id'] for s in before['shifts'] if s['assignment_type_id'] == optional), person)]
    quota, = result['validation']['quota_report']['rows']
    assert quota['actual'] == 1
    assert quota['status'] == ('met' if amount == 1 else 'below_minimum')
    assert sum(f['code'] == 'QUOTA_BELOW_MINIMUM' for f in result['validation']['findings']) == int(amount > 1)
    after = copy.deepcopy(before)
    for shift in after['shifts']:
        shift['participants'].extend(a['participant'] for a in result['additions'] if a['shift_id'] == shift['id'])
    score = result['summary']['score_saved']
    assert score == schedule_score(after, evaluate(after))
    assert score['components']['rules']['value'] == (1 if advisory else None)
    assert result['compiled_component_values']['rules'] == (1 if advisory else None)
    assert not any(c['component'] == 'rules' for c in score['contributions'])


def test_diagnostic_quota_minimum_preserves_staffing_priority(h):
    person = h.seed['people'][0]
    optional = h.configure('assignment_types', {'name': 'Optional quota duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': []}})['record']['id']
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'metric': 'duties', 'comparison': 'minimum', 'amount': 1, 'assignment_type_ids': [optional]},
             {'person_id': person})
    h.policy({'kind': 'restriction', 'weekdays': [0]})
    workspace = h.shift(h.workspace(), typ=optional, people=[])['workspace']
    workspace = h.shift(workspace, location=1, people=[])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00',
                        end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(workspace)
    data['people'] = {person: data['people'][person]}
    result = generate(data, 5, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps'
    required = next(s for s in data['shifts'] if s['location_id'] == h.seed['locations'][1])
    assert [a['shift_id'] for a in result['additions']] == [required['id']]
    quota, = result['validation']['quota_report']['rows']
    assert quota['actual'] == 0 and quota['status'] == 'below_minimum'


@pytest.mark.parametrize('diagnostic', [False, True])
@pytest.mark.parametrize('safeguard', ['rest', 'maximum'])
def test_diagnostic_proposal_exposes_gaps_without_relaxing_rest_or_quota_maximum(h, diagnostic, safeguard):
    person = h.seed['people'][0]
    if safeguard == 'rest':
        h.policy({'kind': 'min_rest', 'hours': 24})
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    quotas = [('minimum', 2)] + ([('maximum', 1)] if safeguard == 'maximum' else [])
    for comparison, amount in quotas:
        h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                  'metric': 'duties', 'comparison': comparison, 'amount': amount}, {'person_id': person})
    w = h.shift(h.workspace(), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    original = copy.deepcopy(data)
    result = generate(data, 5, diagnostic_proposal=diagnostic)
    assert data == original
    if not diagnostic:
        assert result['status'] == 'requirements_conflict'
        assert not result['additions']
        return
    assert result['status'] == 'candidate_with_gaps', result
    assert result['diagnostic_proposal'] and not result['optimality_proven']
    assert len(result['additions']) == 1
    errors = {f['code'] for f in result['validation']['findings'] if f['severity'] == 'error'}
    assert errors == {'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'QUOTA_BELOW_MINIMUM'}
    assert not result['validation']['valid']
    with pytest.raises(ValueError, match='cannot certify feasibility'):
        generate(data, 5, diagnostic_proposal=True, feasibility_only=True)


def test_context_check_preserves_direct_shortage_after_conflict_diagnosis(h):
    h.policy({'kind': 'restriction', 'weekdays': [6]})
    w = h.shift(h.workspace(), people=[])['workspace']
    result = generate(h.snapshot(w), 5, feasibility_only=True)
    assert result['status'] == 'requirements_conflict'
    shortage = next(d for d in result['diagnostics'] if d['code'] == 'INSUFFICIENT_WHOLE_DUTY_CANDIDATES')
    assert shortage['required'] == 1 and shortage['available_upper_bound'] == 0
    assert shortage['candidates'] and shortage['input_fingerprint']
    assert not result['diagnostics_complete']


def test_context_check_reports_bad_credit_precision_despite_another_staffing_shortage(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'metric': 'session_units', 'comparison': 'minimum', 'amount': 1}, {'person_id': person})
    h.policy({'kind': 'restriction', 'weekdays': [0]})
    typ = h.configure('assignment_types', {'name': 'FM fractional clinic credit', 'starts_on': '2020-01-01',
        'definition': {'requirements': [], 'session_units': 0.0000000001}})['record']
    w = h.shift(h.workspace(), typ=typ['id'], people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    result = generate(data, 5, feasibility_only=True)
    assert result['status'] == 'invalid_inputs', result
    assert 'QUOTA_PRECISION_UNSUPPORTED' in {i['code'] for i in result['issues']}
    assert result['diagnostics']  # The independent shortage is still evidenced.
    assert result['additions'] == result['removals'] == []


@pytest.mark.parametrize('fixed', [False, True])
def test_extra_cover_keeps_manual_regular_placements_without_inventing_overtime_permission(h, fixed):
    from .test_overtime_extra_cover import extra_type
    duty_type = extra_type(h, 'gap')
    person = h.seed['people'][0]
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[{
        'person_id': person, 'start': '2026-10-04T08:00:00+02:00',
        'end': '2026-10-04T12:00:00+02:00', 'overtime': False, 'fixed': fixed,
    }])['workspace']
    data = h.snapshot(workspace)
    data['people'] = {person: data['people'][person]}
    data['generation_options'] = {'mode': 'rebalance' if fixed else 'fill_gaps'}
    result = generate(data, 5)
    assert result['status'] == 'candidate_feasible', result
    assert result['additions'] == result['removals'] == []
    assert result['validation']['valid']
    assert {f['code'] for f in result['validation']['findings']} == {'EXTRA_COVER_NOT_OVERTIME', 'OVERTIME_NOT_ALLOWED'}


def test_extra_cover_rebalance_converts_regular_placement_with_overtime_permission(h):
    from .test_overtime_extra_cover import extra_type
    duty_type = extra_type(h, 'gap')
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[{
        'person_id': person, 'start': '2026-10-04T08:00:00+02:00',
        'end': '2026-10-04T12:00:00+02:00', 'overtime': False, 'fixed': False,
    }])['workspace']
    data = h.snapshot(workspace)
    data['people'] = {person: data['people'][person]}
    data['generation_options'] = {'mode': 'rebalance'}
    original, = data['shifts'][0]['participants']

    result = generate(data, 5)

    assert result['status'] == 'candidate_feasible', result
    assert result['optimality_proven'] and result['validation']['valid']
    removal, = result['removals']
    addition, = result['additions']
    assert removal['assignment_id'] == original['id']
    assert addition['participant']['person_id'] == person
    assert addition['participant']['overtime'] is True
    assert 'EXTRA_COVER_NOT_OVERTIME' not in {f['code'] for f in result['validation']['findings']}
    assert result['compiled_component_values']['stability'] == 0
    assert result['objective_components']['stability']['value'] == 0


def test_extra_cover_feasibility_and_unknown_search_never_claim_optimality(h, monkeypatch):
    from .test_overtime_extra_cover import extra_type
    duty_type = extra_type(h)
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    data = h.snapshot(workspace)
    feasible = generate(data, 5, feasibility_only=True)
    assert feasible['status'] == 'candidate_feasible' and feasible['validation']['valid']
    assert not feasible['optimality_proven']
    monkeypatch.setattr(SolverControl, 'solve', lambda *args, **kwargs: cp_model.UNKNOWN)
    unknown = generate(data, 5)
    assert unknown['status'] == 'needs_more_time'
    assert unknown['additions'] == unknown['removals'] == []
    assert not unknown.get('optimality_proven', False)
