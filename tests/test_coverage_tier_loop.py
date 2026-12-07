"""Regression coverage for tier continuation, budgets and stage receipts."""
import copy
from datetime import timedelta
from random import Random
from threading import Event
from types import SimpleNamespace

import pytest
from ortools.sat.python import cp_model
from pydantic import ValidationError

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat, fill_priority, solver_control
from packages.domain.cp_sat import generate
from packages.domain.fill_priority import FillPriority, allocation_tier
from packages.domain.generation import generate as greedy_generate
from packages.domain.solver_control import SolverControl
from packages.domain.solver_resume import compress_state
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.scheduler_departments import apply, department


def tier_loop_data(h):
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'day'}, severity='advisory')
    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    data['people'] = {pid: data['people'][pid] for pid in h.seed['people'][:2]}
    data['shifts'][0]['type_snapshot']['definition']['requirements'] = [
        {'minimum': 0, 'target': 1, 'maximum': 1, 'from_minute': 0, 'to_minute': None,
         'capabilities': [], 'distinct_capability_seats': False}]
    data['generation_options'] = {'shortlist_width': 0, 'allocation_order': 'tiered'}
    return data


def synthetic_fill_tiers(monkeypatch, count):
    # Fixed-by-constraint positive costs exercise real search rather than the domain-floor shortcut.
    def objectives(self, stage=None):
        if stage not in (None, 'desired'):
            return []
        rows = []
        for index in range(count):
            cost = self.model.new_int_var(0, 1, f'synthetic_fill_{index}')
            self.model.add(cost == 1)
            rows.append((f'fill:desired:synthetic-{index}', [cost], 0))
        return rows
    monkeypatch.setattr(FillPriority, 'objectives', objectives)


@pytest.fixture
def search_clock(monkeypatch):
    elapsed = [0.0]
    clock = SimpleNamespace(monotonic=lambda: elapsed[0], thread_time=solver_control.time.thread_time)
    monkeypatch.setattr(cp_sat, 'time', clock)
    monkeypatch.setattr(solver_control, 'time', clock)
    return elapsed


@pytest.mark.parametrize('source', ['close', 'heartbeat'])
def test_added_time_restarts_at_the_first_skipped_stage(h, monkeypatch, search_clock, source):
    data = tier_loop_data(h)
    synthetic_fill_tiers(monkeypatch, 2)
    first_fill, second_fill = 'fill:desired:synthetic-0', 'fill:desired:synthetic-1'
    original = SolverControl.solve
    controls, searched, admitted, closed = [], [], [], []
    extension = {}

    def solve(control, solver, model, tier):
        controls.append(control)
        if tier is not None:
            searched.append(control.context['objective_names'][tier])
        return original(control, solver, model, tier)

    def progress(update):
        if update['stage'] != 'improving' or 'shared_validation_passed' in update:
            return
        name = update['objective_names'][update['tier']]
        admitted.append(name)
        if name == first_fill:
            controls[-1].incumbent_latency_seconds = 20
        if name == 'weighted' and source == 'heartbeat':
            extension['minutes'] = 2

    def close_search(extension_after, spent):
        closed.append((extension_after, spent))
        if source == 'close':
            extension['minutes'] = 2

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 12, progress=progress, search_control=lambda: extension, close_search=close_search)
    first_skip = admitted.index(first_fill)
    assert admitted[first_skip:first_skip + 3] == [first_fill, second_fill, 'weighted']
    assert searched[-3:] == [first_fill, second_fill, 'weighted']
    assert closed == ([(12, 0)] if source == 'close' else [])
    rows = {row['name']: row for row in result['objectives']}
    assert all(rows[name]['search_status'] == 'OPTIMAL' for name in (first_fill, second_fill, 'weighted'))
    assert result['validation']['valid'] and result['optimality_proven']


def test_added_time_reopens_fill_stage_skipped_after_its_share_was_spent(h, monkeypatch, search_clock):
    data = tier_loop_data(h)
    data['generation_options']['fill_tier_time_share'] = 0.25
    synthetic_fill_tiers(monkeypatch, 2)
    first_fill, second_fill = 'fill:desired:synthetic-0', 'fill:desired:synthetic-1'
    original = SolverControl.solve
    extension, closed = {}, []

    def solve(control, solver, model, tier):
        status = original(control, solver, model, tier)
        if tier is not None and control.context['objective_names'][tier] == first_fill:
            search_clock[0] += 3  # The first stage proves its optimum after spending the whole fill share.
        return status

    def close_search(extension_after, spent):
        closed.append((extension_after, spent))
        extension['minutes'] = 2

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 12, search_control=lambda: extension, close_search=close_search)
    rows = {row['name']: row for row in result['objectives']}
    assert closed, 'The skipped fill stage never asked for added time'
    assert all(rows[name]['search_status'] == 'OPTIMAL' for name in (first_fill, second_fill, 'weighted'))
    assert result['validation']['valid']


@pytest.mark.parametrize('extend', [False, True])
def test_exhausted_infeasibility_confirmation_checks_for_added_time(h, monkeypatch, search_clock, extend):
    data = tier_loop_data(h)
    solve, solve_once = SolverControl.solve, SolverControl._solve_once
    presolve, closed = [], []
    extension = {}

    def solve_with_presolve(control, solver, model, tier):
        if tier is not None and control.context['objective_names'][tier] == 'weighted':
            solver.parameters.cp_model_presolve = True
        return solve(control, solver, model, tier)

    def return_infeasible(control, solver, model, tier, *, extend_slice=True):
        if len(presolve) < 2 and tier is not None and control.context['objective_names'][tier] == 'weighted':
            assert model.proto.solution_hint.vars
            presolve.append(solver.parameters.cp_model_presolve)
            control.search_spent += 5 if solver.parameters.cp_model_presolve else 55
            return cp_model.INFEASIBLE
        return solve_once(control, solver, model, tier, extend_slice=extend_slice)

    def close_search(extension_after, spent):
        closed.append((extension_after, spent))
        if extend:
            extension['minutes'] = 2

    monkeypatch.setattr(SolverControl, 'solve', solve_with_presolve)
    monkeypatch.setattr(SolverControl, '_solve_once', return_infeasible)
    result = generate(data, 60, search_control=lambda: extension, close_search=close_search)
    assert presolve == [True, False] and closed == [(60, 60)]
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    assert result['solver_status'] == ('OPTIMAL' if extend else 'FEASIBLE')
    assert result['search_elapsed_seconds'] == 60 and len(result['additions']) == 1
    weighted = next(row for row in result['objectives'] if row['name'] == 'weighted')
    assert weighted['search_status'] == ('OPTIMAL' if extend else 'INFEASIBLE')
    assert weighted['proven_optimal'] == extend
    assert weighted.get('solver_inconsistency', False) != extend
    assert any('INFEASIBLE' in warning for warning in result['warnings'])


@pytest.mark.parametrize('extend_before_admission', [False, True])
def test_add_time_reopens_fill_with_its_configured_share(h, monkeypatch, search_clock, extend_before_admission):
    data = tier_loop_data(h)
    data['generation_options'].update(fill_tier_time_share=0.25, stop_without_improvement_seconds=0)
    synthetic_fill_tiers(monkeypatch, 1)
    fill = 'fill:desired:synthetic-0'
    solve, native = SolverControl.solve, cp_model.CpSolver.solve
    stop_search = cp_model.CpSolver.stop_search
    slices, extension = [], {}
    limit_reached = Event()
    first_fill_solver = None

    def solve_tier(control, solver, model, tier):
        nonlocal first_fill_solver
        if tier is not None:
            name = control.context['objective_names'][tier]
            slices.append((name, solver.parameters.max_time_in_seconds))
            if name == fill and first_fill_solver is None:
                first_fill_solver = solver
        return solve(control, solver, model, tier)

    def interrupt(solver):
        if solver is first_fill_solver:
            limit_reached.set()
        stop_search(solver)

    def native_solve(solver, model, callback):
        status = native(solver, model, callback)
        if solver is first_fill_solver:
            assert status == cp_model.OPTIMAL
            extension['minutes'] = 2
            search_clock[0] += 15
            assert limit_reached.wait(5), 'The active fill stage exceeded its original allocation'
            return cp_model.FEASIBLE
        return status

    def progress(update):
        if (extend_before_admission and first_fill_solver is None and update['stage'] == 'improving'
                and update['objective_names'][update['tier']] == fill):
            extension['minutes'] = 2

    monkeypatch.setattr(SolverControl, 'solve', solve_tier)
    monkeypatch.setattr(cp_model.CpSolver, 'solve', native_solve)
    monkeypatch.setattr(cp_model.CpSolver, 'stop_search', interrupt)
    result = generate(data, 60, search_control=lambda: extension, progress=progress)
    assert slices[-3:] == [(fill, 15), (fill, 15), ('weighted', 105)]
    row = next(row for row in result['objectives'] if row['name'] == fill)
    assert row['search_status'] == 'OPTIMAL' and row['proven_optimal']
    assert result['validation']['valid'] and result['optimality_proven']


@pytest.mark.parametrize('ending', ['later_optimum', 'later_infeasible', 'clock'])
def test_tier_search_keeps_the_reason_for_an_unproven_run(h, monkeypatch, ending):
    data = tier_loop_data(h)
    synthetic_fill_tiers(monkeypatch, 2)
    elapsed = [0.0]
    now = [aware('2026-01-01T11:59:00+00:00')]
    if ending == 'clock':
        data['organisation']['timezone'] = 'UTC'
        data['generation_options']['stop_by'] = '12:00'
    original, native = SolverControl.solve, cp_model.CpSolver.solve
    stop_search = cp_model.CpSolver.stop_search
    slice_stopped = Event()
    limited_solver, limit = None, None
    searched, setup = [], []
    first_fill, second_fill = 'fill:desired:synthetic-0', 'fill:desired:synthetic-1'

    def interrupt(solver):
        if solver is limited_solver:
            slice_stopped.set()
        stop_search(solver)

    def native_solve(solver, model, callback):
        if ending == 'later_infeasible' and searched and searched[-1] == second_fill:
            native(solver, cp_model.CpModel(), None)
            return cp_model.INFEASIBLE
        status = native(solver, model, callback)
        if solver is limited_solver:
            assert status == cp_model.OPTIMAL
            elapsed[0] += limit
            assert slice_stopped.wait(5), 'The watcher did not record the tier slice cutoff'
            return cp_model.FEASIBLE
        return status

    def solve(control, solver, model, tier):
        nonlocal limited_solver, limit
        if tier is None:
            return original(control, solver, model, tier)
        name = control.context['objective_names'][tier]
        searched.append(name)
        if name == first_fill:
            limited_solver, limit = solver, solver.parameters.max_time_in_seconds
        status = original(control, solver, model, tier)
        if name == first_fill and ending == 'clock':
            now[0] = aware('2026-01-01T12:00:00+00:00')
        if name == second_fill and ending == 'later_infeasible':
            assert status == cp_model.INFEASIBLE
            assert control.stop_reason == 'slice_limit' and control.last_search_stop_reason is None
        return status

    def progress(update):
        if update['stage'] == 'improving' and 'shared_validation_passed' not in update:
            setup.append(update['objective_names'][update['tier']])

    monkeypatch.setattr(solver_control.time, 'monotonic', lambda: elapsed[0])
    monkeypatch.setattr(solver_control, 'utc_now', lambda: now[0])
    monkeypatch.setattr(SolverControl, 'solve', solve)
    monkeypatch.setattr(cp_model.CpSolver, 'solve', native_solve)
    monkeypatch.setattr(cp_model.CpSolver, 'stop_search', interrupt)
    result = generate(data, 60, progress=progress)
    rows = {row['name']: row for row in result['objectives']}
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    assert result['solver_status'] == 'FEASIBLE' and not result['optimality_proven']
    assert rows[first_fill]['search_status'] == 'FEASIBLE' and not rows[first_fill]['proven_optimal']
    if ending == 'clock':
        assert searched[-1] == setup[-1] == first_fill
        assert second_fill not in rows and 'weighted' not in rows
        assert result['search_stop']['reason'] == 'clock'
    else:
        assert searched[-2:] == [second_fill, 'weighted']
        assert rows['weighted']['search_status'] == 'OPTIMAL'
        assert result['search_stop']['reason'] == 'time_limit'


@pytest.mark.parametrize('failure', [cp_model.UNKNOWN, cp_model.INFEASIBLE])
def test_unknown_fill_tier_continues_to_later_tiers_without_claiming_optimality(h, monkeypatch, failure):
    data = tier_loop_data(h)
    synthetic_fill_tiers(monkeypatch, 2)
    original, searched = SolverControl.solve, []

    def solve(self, solver, model, tier):
        if tier is not None:
            name = self.context['objective_names'][tier]
            searched.append(name)
            if name == 'fill:desired:synthetic-0':
                assert self.remaining() > 0
                return failure
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 10, deterministic=True)
    assert searched[-2:] == ['fill:desired:synthetic-1', 'weighted'], searched
    rows = {row['name']: row for row in result['objectives']}
    assert not rows['fill:desired:synthetic-0']['proven_optimal']
    assert rows['fill:desired:synthetic-0']['search_status'] == cp_model.CpSolver().status_name(failure)
    assert rows['fill:desired:synthetic-0']['value'] == 1
    assert rows['fill:desired:synthetic-0'].get('solver_inconsistency', False) == (failure == cp_model.INFEASIBLE)
    warnings = [warning for warning in result.get('warnings', []) if 'Solver inconsistency' in warning]
    assert bool(warnings) == (failure == cp_model.INFEASIBLE)
    if warnings:
        assert 'desired cover' in warnings[0] and 'fill:desired:synthetic-0' not in warnings[0] and 'INFEASIBLE' in warnings[0]
        assert len(warnings) == 1
    assert result['weighted_status'] == 'FEASIBLE' and not result['optimality_proven']
    assert result['validation']['valid'] and result['status'] == 'candidate_feasible'


def test_unknown_coverage_does_not_start_later_tiers(h, monkeypatch):
    data = tier_loop_data(h)
    data['shifts'][0]['type_snapshot']['definition']['requirements'][0]['target'] = 1
    original, searched = SolverControl.solve, []

    def solve(self, solver, model, tier):
        if tier is not None:
            name = self.context['objective_names'][tier]
            searched.append(name)
            if name == 'coverage':
                self.last_solve_deterministic_time = 0
                return cp_model.UNKNOWN
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 10, deterministic=True)
    assert searched == ['coverage', 'coverage']
    assert result['weighted_status'] == 'UNKNOWN'
    assert not result['optimality_proven']


@pytest.mark.parametrize('failure', [cp_model.UNKNOWN, cp_model.INFEASIBLE])
def test_no_incumbent_coverage_failure_falls_through_to_full_pass(h, monkeypatch, failure):
    data, _ = department(h, 7, people=5, days=2, rules='none', leave_rate=0)
    data['generation_options'] = {'shortlist_width': 1}
    original, searched = SolverControl.solve, []

    def solve(self, solver, model, tier):
        if tier is not None:
            name = self.context['objective_names'][tier]
            searched.append((name, self.context.get('candidates')))
            if name == 'coverage' and self.context.get('candidates') == 'shortlist':
                self.last_solve_deterministic_time = 0
                return failure
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 5, deterministic=True)
    coverage_attempts = [candidates for name, candidates in searched if name == 'coverage']
    assert coverage_attempts and coverage_attempts[0] == 'shortlist'
    assert 'all' in coverage_attempts
    assert result['status'] == 'candidate_feasible', result
    assert result['weighted_status'] in {'FEASIBLE', 'OPTIMAL'}


def test_coverage_gate_reports_skipped_later_tiers(h, monkeypatch):
    data = tier_loop_data(h)
    requirement = data['shifts'][0]['type_snapshot']['definition']['requirements'][0]
    requirement.update(minimum=3, target=4, maximum=4)
    requirement['capabilities'] = []
    resume = {}
    baseline = generate(data, 5, deterministic=True, diagnostic_proposal=True, checkpoint=lambda state: resume.update(copy.deepcopy(state)))
    assert baseline['status'] == 'candidate_with_gaps' and resume.get('model') and resume.get('checkpoint_assignments')
    original, seen = SolverControl.solve, []

    def solve(self, solver, model, tier):
        if tier is not None:
            name = self.context['objective_names'][tier]
            seen.append((name, self.context.get('candidates')))
            if name == 'coverage':
                self.last_solve_deterministic_time = 0
                return cp_model.UNKNOWN
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True, resume_state=resume)
    rows = {row['name']: row for row in result['objectives']}
    assert rows['coverage']['search_status'] == 'UNKNOWN'
    assert result['status'] == 'candidate_with_gaps'
    baseline_values = {row['name']: row['value'] for row in baseline['objectives']}
    assert rows['desired_coverage']['value'] == baseline_values['desired_coverage']
    assert rows['weighted']['value'] == baseline_values['weighted']
    assert rows['desired_coverage']['search_status'] == 'NOT_RUN'
    assert rows['weighted']['search_status'] == 'NOT_RUN'
    assert rows['desired_coverage']['value'] is None or rows['desired_coverage']['value'] != rows['coverage']['value']
    warnings = [warning for warning in result.get('warnings', []) if 'Skipped later stages' in warning]
    assert len(warnings) == 1
    assert result['weighted_status'] == 'UNKNOWN'


def test_proven_coverage_does_not_report_skipped_later_tiers(h, monkeypatch):
    data = tier_loop_data(h)
    requirement = data['shifts'][0]['type_snapshot']['definition']['requirements'][0]
    requirement.update(minimum=1, target=2, maximum=2)
    resume = {}
    baseline = generate(data, 5, deterministic=True, diagnostic_proposal=True, checkpoint=lambda state: resume.update(copy.deepcopy(state)))
    assert baseline['status'] in {'candidate_feasible', 'candidate_with_gaps'} and resume.get('model') and resume.get('checkpoint_assignments')
    assert next(row for row in baseline['objectives'] if row['name'] == 'coverage')['value'] == 0
    original = SolverControl.solve

    def solve(self, solver, model, tier):
        if tier is not None and self.context['objective_names'][tier] == 'coverage':
            self.last_solve_deterministic_time = 0
            return cp_model.UNKNOWN
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True, resume_state=resume)
    rows = {row['name']: row for row in result['objectives']}
    assert result['preparation_reused']
    assert rows['coverage']['proven_optimal']
    assert rows['desired_coverage'].get('search_status') != 'NOT_RUN'
    assert rows['weighted'].get('search_status') != 'NOT_RUN'
    assert not any('Skipped later stages' in warning for warning in result.get('warnings', []))


@pytest.mark.parametrize('target, expected', [
    (None, ['coverage', 'weighted']),
    (0, ['coverage', 'weighted']),
    (1, ['coverage', 'desired_coverage', 'weighted']),
])
def test_desired_coverage_stage_requires_an_explicit_target(h, target, expected):
    data = tier_loop_data(h)
    data['generation_options']['allocation_order'] = 'weighted'
    data['shifts'][0]['type_snapshot']['definition']['requirements'][0]['target'] = target
    tiers = []
    result = generate(data, 5, _on_objectives=lambda model, rows: tiers.extend(rows))
    assert result['status'] == 'model_ready'
    assert [name for name, _, _ in tiers] == expected


def test_fillable_desired_cover_reaches_zero_before_quality_search():
    from tests.test_schedule_score_scale import department as score_department

    data = score_department()
    data['people'] = dict(list(data['people'].items())[:45])
    for index, person in enumerate(data['people'].values(), 1):
        person['display_name'] = f'Person {index:04d}'
    data['memberships'] = [row for row in data['memberships'] if row['person_id'] in data['people']]
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] in data['people']]
    data['availability'] = []
    data['policies'] = [row for row in data['policies'] if row['kind'] == 'balance_goal']
    data['shifts'] = data['shifts'][:15]
    for shift in data['shifts']:
        shift.update(start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', participants=[], locked=False)
        shift['type_snapshot']['definition']['requirements'][0].update(minimum=2, target=3, maximum=3)
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    data['fingerprint'] = 'fillable-desired-cover'
    data['generation_options'] = {'shortlist_width': 0}

    result = generate(data, 0.05, workers=1, deterministic=True)

    assert result['status'] == 'candidate_feasible', result
    assert result['validation']['error_count'] == 0
    desired = next(row for row in result['objectives'] if row['name'] == 'desired_coverage')
    assert desired['value'] == 0 and desired['proven_optimal'], result['objectives']
    assert len(result['additions']) == 45


def test_diagnostic_desired_cover_improves_on_required_only_hint(h, monkeypatch):
    data = tier_loop_data(h)
    data['generation_options']['allocation_order'] = 'weighted'
    required = data['shifts'][0]
    desired = copy.deepcopy(required)
    desired.update(id=required['id'] + '-desired', start='2026-10-06T08:00:00+02:00',
                   end='2026-10-06T12:00:00+02:00')
    required['type_snapshot']['definition']['requirements'][0].update(minimum=3, target=None, maximum=3)
    data['shifts'].append(desired)
    data['focus_ids'].append(desired['id'])
    original = SolverControl.solve

    def solve(self, solver, model, tier):
        name = self.context['objective_names'][tier] if tier is not None else None
        if name == 'coverage':
            # Start with a required-only incumbent, leaving the desired shift empty.
            model = model.clone()
            for index, variable in enumerate(model.proto.variables):
                if variable.name.startswith(desired['id'] + ':'):
                    model.add(model.get_bool_var_from_proto_index(index) == 0)
        elif name == 'desired_coverage' and not solver.parameters.cp_model_presolve:
            # Model the short search that found only its complete hint.
            solver.parameters.fix_variables_to_their_hinted_value = True
            assert original(self, solver, model, tier) == cp_model.OPTIMAL
            return cp_model.FEASIBLE
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 2, workers=1, deterministic=True, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps', result
    rows = {row['name']: row for row in result['objectives']}
    minutes = int((aware(required['end']) - aware(required['start'])).total_seconds() / 60)
    assert rows['coverage']['value'] == minutes and rows['coverage']['proven_optimal']
    assert rows['desired_coverage']['value'] == 0 and rows['desired_coverage']['proven_optimal']
    assert sum(row['shift_id'] == desired['id'] for row in result['additions']) == 1


@pytest.mark.parametrize('proven', [False, True])
def test_desired_shortfall_receipt_distinguishes_search_from_proof(h, monkeypatch, proven):
    data = tier_loop_data(h)
    data['generation_options']['allocation_order'] = 'weighted'
    data['shifts'][0]['type_snapshot']['definition']['requirements'][0].update(minimum=1, target=3, maximum=3)
    original = SolverControl.solve

    def solve(self, solver, model, tier):
        status = original(self, solver, model, tier)
        if not proven and tier is not None and self.context['objective_names'][tier] == 'desired_coverage':
            return cp_model.FEASIBLE
        return status

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 5, deterministic=True)
    desired = next(row for row in result['objectives'] if row['name'] == 'desired_coverage')
    assert result['status'] == 'candidate_feasible' and result['validation']['error_count'] == 0
    assert len(result['additions']) == 2 and desired['value'] > 0
    assert desired['proven_optimal'] is proven
    warning = next(row for row in result['warnings'] if row.startswith('Desired cover remains short'))
    assert f"{desired['value']} seat-minutes" in warning
    assert ('This shortfall is proven unavoidable' in warning) is proven
    assert ('without proving' in warning) is not proven


@pytest.mark.parametrize('diagnostic', [False, True], ids=['strict', 'diagnostic'])
@pytest.mark.parametrize('allocation_order', ['tiered', 'weighted'])
def test_random_small_instances_preserve_the_required_only_optimum(h, monkeypatch, diagnostic, allocation_order):
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'service_ids': [h.seed['services'][0]]}, 'advisory')
    template = tier_loop_data(h)
    rng = Random(668)
    solve = SolverControl.solve
    observed_optima = set()
    for case in range(10):
        data = copy.deepcopy(template)
        people = rng.randint(1, 2)
        data['people'] = dict(list(data['people'].items())[:people])
        data['generation_options']['allocation_order'] = allocation_order
        shifts, remaining = [], people
        for index in range(rng.randint(2, 4)):
            shift = copy.deepcopy(template['shifts'][0])
            shift['id'] = f'{shift["id"]}-{index}'
            shift['end'] = (aware(shift['start']) + timedelta(hours=rng.choice((1, 2, 8)))).isoformat()
            minimum = rng.randint(0, 2 if diagnostic else remaining)
            remaining -= minimum
            requirement = shift['type_snapshot']['definition']['requirements'][0]
            requirement.update(minimum=minimum, target=minimum + rng.randint(1, 3), maximum=None)
            shift['service_ids'] = [h.seed['services'][index % 2]]
            shifts.append(shift)
        data.update(shifts=shifts, focus_ids=[shift['id'] for shift in shifts])
        for ident, location in data['locations'].items():
            location['capacity'] = len(shifts)
            data['place_capacity']['limits'][ident] = len(shifts)
        frozen = copy.deepcopy(data)
        captured = []
        ready = generate(data, 5, diagnostic_proposal=diagnostic,
                         _on_objectives=lambda model, tiers: captured.append((model, tiers)))
        assert ready['status'] == 'model_ready', (case, ready.get('issues'), ready.get('message'))
        model, tiers = captured[0]
        coverage = cp_model.FlatIntExpr(sum(next(terms for name, terms, _ in tiers if name == 'coverage')))
        model.minimize(coverage)
        oracle = cp_model.CpSolver()
        oracle.parameters.num_workers = 1
        oracle.parameters.max_time_in_seconds = 2
        assert oracle.solve(model) == cp_model.OPTIMAL, case
        optimum = oracle.value(coverage)
        observed_optima.add(optimum)
        observed = []

        def watched(self, solver, candidate, tier):
            status = solve(self, solver, candidate, tier)
            if tier is not None and status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                solution = solver.response_proto.solution
                value = coverage.offset + sum(c * solution[v.index] for v, c in zip(coverage.vars, coverage.coeffs))
                observed.append((self.context['objective_names'][tier], value))
            return status

        with monkeypatch.context() as patch:
            patch.setattr(SolverControl, 'solve', watched)
            result = generate(data, 5, deterministic=True, diagnostic_proposal=diagnostic)
        assert data == frozen
        assert result['status'] == ('candidate_with_gaps' if diagnostic else 'candidate_feasible'), (case, result)
        final = next(row for row in result['objectives'] if row['name'] == 'coverage')
        assert final['value'] == optimum and final['proven_optimal'], (case, optimum, result)
        assert observed and observed[0][0] == 'coverage'
        assert all(value == optimum for _, value in observed), (case, optimum, observed)
        assert observed[-1][0] == 'weighted', observed
    assert 0 in observed_optima
    if diagnostic:
        assert any(value > 0 for value in observed_optima)


@pytest.mark.parametrize('mismatch', [False, True], ids=['normal', 'injected-mismatch'])
def test_validator_required_cover_deficit_matches_the_coverage_receipt(h, monkeypatch, mismatch):
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    data = tier_loop_data(h)
    data['generation_options']['allocation_order'] = 'weighted'
    first = data['shifts'][0]
    first['type_snapshot']['definition']['requirements'][0].update(minimum=3, target=4, maximum=4)
    second = copy.deepcopy(first)
    second.update(id=first['id'] + '-short', end=(aware(first['start']) + timedelta(hours=1)).isoformat())
    second['type_snapshot']['definition']['requirements'][0].update(minimum=2, target=3, maximum=3)
    data['shifts'].append(second)
    data['focus_ids'].append(second['id'])
    if mismatch:
        original_deficit = cp_sat._required_coverage_deficit
        monkeypatch.setattr(cp_sat, '_required_coverage_deficit',
                            lambda validation: original_deficit(validation) + 1)
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps', result
    validation = evaluate(apply(data, result))
    gaps = [row for row in finding_observations(validation)
            if row['code'] in {'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP'} and row['severity'] == 'error']
    assert {row['code'] for row in gaps} == {'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP'}
    deficit = sum((aware(row['end']) - aware(row['start'])).total_seconds() / 60
                  * (row['detail']['required'] - row['detail']['available']) for row in gaps)
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert deficit == coverage['value'] > 0
    warnings = [warning for warning in result.get('warnings', []) if 'Solver inconsistency' in warning]
    assert bool(warnings) is mismatch
    assert coverage.get('solver_inconsistency', False) is mismatch
    assert coverage['proven_optimal'] is not mismatch
    if warnings:
        assert 'required cover' in warnings[0]


@pytest.mark.parametrize('obligation', ['pooled-cover', 'duty-lead', 'concurrent-lead',
                                        'captured-and-live-duty', 'captured-and-live-concurrent'])
def test_coverage_receipt_retains_the_source_of_live_safety_obligations(h, obligation):
    from apps.api.workspace_baselines import _distinct_live_policy
    from tests.test_engine_workload_review import policy as synthetic_policy
    from tests.test_governed_leadership import line as lead_line

    data = tier_loop_data(h)
    shift = data['shifts'][0]
    captured = obligation.startswith('captured-and-live-')
    scope = None
    if obligation == 'pooled-cover':
        rule = {'kind': 'minimum_cover', 'minimum': 2, 'aggregation': 'service_group'}
        scope = {'service_ids': shift['service_ids']}
        code = 'SCOPED_COVERAGE_GAP'
    else:
        line = lead_line(shift['assignment_type_id'], [h.seed['people'][2]])
        if obligation in ('concurrent-lead', 'captured-and-live-concurrent'):
            line['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
        rule = {'kind': 'catalogue', 'id': 'team_leads', 'catalogue_version': 1, 'lines': [line]}
        code = 'LEAD_GAP'
    policy = synthetic_policy(data, rule, scope)
    live = _distinct_live_policy({**policy, '_current_safety_scope': True})
    assert live['id'] != policy['id']
    if captured:
        data['policies'].append(policy)
    data['policies'].append(live)

    checkpoints = []
    fresh = generate(data, 5, deterministic=True, diagnostic_proposal=True,
                     checkpoint=lambda state: checkpoints.append(copy.deepcopy(state)))
    preparation = next(state for state in checkpoints if state.get('model'))
    resumed = generate(data, 5, deterministic=True, diagnostic_proposal=True, resume_state=compress_state(preparation))
    assert resumed['preparation_reused']
    for result in (fresh, resumed):
        assert result['status'] == 'candidate_with_gaps', result
        gaps = [row for row in finding_observations(result['validation'])
                if row['code'] == code and row['severity'] == 'error']
        assert len(gaps) == (2 if captured else 1) and {gap['rule_id'] for gap in gaps} == {policy['id']}
        coverage, = (row for row in result['objectives'] if row['name'] == 'coverage')
        # A duty has one binding floor. Concurrent requirements each count their own group.
        assert coverage['value'] == (480 if obligation == 'captured-and-live-concurrent' else 240)
        assert not coverage.get('solver_inconsistency', False), result['warnings']
        assert coverage['proven_optimal']


@pytest.mark.parametrize('kind,code', [('restriction', 'RESTRICTION'),
                                     ('maximum_participants', 'SCOPED_PARTICIPANT_LIMIT'),
                                     ('lead-cap', 'LEAD_GAP'),
                                     ('lead-qualification', 'LEAD_NOT_QUALIFIED')])
@pytest.mark.parametrize('sibling', [False, True], ids=['live-only', 'with-advisory-copy'])
def test_diagnostic_rejects_errors_from_a_distinct_live_safety_rule(h, kind, code, sibling):
    from apps.api.workspace_baselines import _distinct_live_policy
    from tests.test_engine_workload_review import policy as synthetic_policy
    from tests.test_governed_leadership import line as lead_line

    data = h.snapshot(h.shift(h.workspace(), people=h.seed['people'][:2])['workspace'])
    scope = None
    if kind == 'restriction':
        rule = {'kind': 'restriction'}
        scope = {'person_id': h.seed['people'][0]}
    elif kind == 'maximum_participants':
        rule = {'kind': 'maximum_participants', 'maximum': 1}
    else:
        shift = data['shifts'][0]
        for participant in shift['participants']:
            participant['team_lead'] = True
        line = (lead_line(shift['assignment_type_id']) if kind == 'lead-cap' else
                lead_line(shift['assignment_type_id'], h.seed['people'][:1], maximum=None))
        rule = {'kind': 'catalogue', 'id': 'team_leads', 'catalogue_version': 1, 'lines': [line]}
    policy = synthetic_policy(data, rule, scope)
    live = _distinct_live_policy({**policy, '_current_safety_scope': True})
    data['policies'] = [live]
    if sibling:
        data['policies'].append(synthetic_policy(data, {'kind': 'max_duties', 'maximum': 1, 'window': 'day'},
                                                 severity='advisory'))
    gaps = [row for row in finding_observations(evaluate(data)) if row['code'] == code]
    assert gaps and all(row['severity'] == 'error' and row['rule_id'] == policy['id'] for row in gaps)
    assert cp_sat._proposal_has_unexpected_errors(data, gaps, lambda finding: False, set(), True)


def test_diagnostic_rejects_unqualified_legacy_duty_lead(h):
    data = h.snapshot(h.shift(h.workspace(), people=h.seed['people'][:1])['workspace'])
    shift = data['shifts'][0]
    shift['type_snapshot']['definition']['lead'] = {
        'minimum': 1, 'maximum': 1, 'capability_ids': [h.seed['supervisor_capability']], 'category_ids': [],
    }
    shift['participants'][0]['team_lead'] = True
    data['grants'] = []
    findings = [row for row in finding_observations(evaluate(data)) if row['code'] == 'LEAD_NOT_QUALIFIED']
    assert findings and all(row['severity'] == 'error' and row['rule_id'] is None for row in findings)
    assert cp_sat._proposal_has_unexpected_errors(data, findings, lambda finding: False, set(), True)


def _scoped_gap_data(h, *, context=False):
    data = tier_loop_data(h)
    first = data['shifts'][0]
    second = copy.deepcopy(first)
    second.update(id=first['id'] + '-outside', start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')
    second['type_snapshot']['definition']['requirements'][0].update(minimum=3, target=None, maximum=3)
    if context:
        second['workspace_id'] = 'published-context'
    data['shifts'].append(second)
    data['focus_ids'] = [first['id'], second['id']]
    data['generation_session_ids'] = [first['id']]
    return data, second['id']


def test_capability_floor_gap_does_not_raise_coverage_mismatch(h):
    data = tier_loop_data(h)
    capability = h.seed['capability']
    requirement = data['shifts'][0]['type_snapshot']['definition']['requirements'][0]
    requirement.update(minimum=0, target=None, maximum=1,
                       capabilities=[{'capability_id': capability, 'minimum': 1}])
    data['grants'] = [grant for grant in data['grants'] if grant['capability_id'] != capability]
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
    assert any(row['code'] == 'CAPABILITY_GAP' for row in result['validation']['findings'])
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert not coverage.get('solver_inconsistency', False), result
    assert not any('Solver inconsistency' in warning for warning in result.get('warnings', [])), result


def test_non_selected_session_gap_does_not_raise_coverage_mismatch(h):
    data, outside_id = _scoped_gap_data(h)
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
    assert any(row['shift_id'] == outside_id and row['code'] == 'COVERAGE_GAP'
               for row in result['validation']['findings'])
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert not coverage.get('solver_inconsistency', False), result
    assert not any('Solver inconsistency' in warning for warning in result.get('warnings', [])), result


def test_context_month_gap_does_not_raise_coverage_mismatch(h):
    data, context_id = _scoped_gap_data(h, context=True)
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
    context_findings = [row for row in result['validation']['findings'] if row['shift_id'] == context_id]
    assert any(row['code'] == 'COVERAGE_GAP' and row.get('context') for row in context_findings)
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert not coverage.get('solver_inconsistency', False), result
    assert not any('Solver inconsistency' in warning for warning in result.get('warnings', [])), result


def test_grouped_lead_gap_does_not_raise_coverage_mismatch(h):
    data = tier_loop_data(h)
    first = data['shifts'][0]
    from tests.test_engine_workload_review import policy as synthetic_policy
    from tests.test_governed_leadership import line as lead_line
    requirement = lead_line(first['assignment_type_id'], [h.seed['people'][2]], minimum=1, maximum=1)
    requirement['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    data['policies'].append(synthetic_policy(data, {
        'kind': 'catalogue', 'id': 'team_leads', 'catalogue_version': 1, 'lines': [requirement]}))
    first.update(start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')
    second = copy.deepcopy(first)
    second.update(id=first['id'] + '-second', start='2026-10-06T10:00:00+02:00', end='2026-10-06T14:00:00+02:00')
    third = copy.deepcopy(first)
    third.update(id=first['id'] + '-third', start='2026-10-06T11:00:00+02:00', end='2026-10-06T15:00:00+02:00')
    data['shifts'] = [first, second, third]
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    for ident, location in data['locations'].items():
        location['capacity'] = len(data['shifts'])
        data['place_capacity']['limits'][ident] = len(data['shifts'])
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
    lead_gaps = [row for row in result['validation']['findings'] if row['code'] == 'LEAD_GAP']
    assert lead_gaps and any(len(row['detail']['affected_shift_ids']) > 1 for row in lead_gaps), result
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert coverage['value'] > 0
    assert not coverage.get('solver_inconsistency', False), result
    assert not any('Solver inconsistency' in warning for warning in result.get('warnings', [])), result


def fill_budget_check(h, monkeypatch, time_share=None):
    data = tier_loop_data(h)
    if time_share is not None:
        data['generation_options']['fill_tier_time_share'] = time_share
    frozen = copy.deepcopy(data)
    synthetic_fill_tiers(monkeypatch, 20)
    original, slices = SolverControl.solve, []

    def solve(self, solver, model, tier):
        status = original(self, solver, model, tier)
        if tier is not None:
            name = self.context['objective_names'][tier]
            budget = solver.parameters.max_deterministic_time
            slices.append((name, budget))
            if name.startswith('fill:'):
                # Deterministic accounting emulates a tier using its entire slice without wall sleeps.
                self.last_solve_deterministic_time = budget
                return cp_model.FEASIBLE
        return status

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 10, deterministic=True)
    assert data == frozen
    fill = [budget for name, budget in slices if name.startswith('fill:')]
    weighted = next(budget for name, budget in slices if name == 'weighted')
    print('fill budget', {'fill_seconds': sum(fill), 'weighted_seconds': weighted, 'slices': slices})
    share = 0.5 if time_share is None else time_share
    assert len(fill) == (0 if share == 0 else 20) and result['validation']['valid']
    assert weighted >= (1 - share) * 9.8, slices
    assert sum(fill) <= share * 10 + 1e-6, slices
    if share == 0:
        assert all(row['search_status'] == 'NOT_RUN' for row in result['objectives'] if row['name'].startswith('fill:'))


def test_many_fill_tiers_reserve_the_configured_post_coverage_share_for_weighted(h, monkeypatch):
    fill_budget_check(h, monkeypatch)


def test_fill_tier_uses_extension_granted_when_search_budget_is_exhausted(h, monkeypatch):
    data = tier_loop_data(h)
    data['shifts'][0]['type_snapshot']['definition']['requirements'][0].update(minimum=1, target=1)
    data['generation_options']['fill_tier_time_share'] = 0.5
    synthetic_fill_tiers(monkeypatch, 1)
    now, update, fill_slices = [100.0], {}, []
    monkeypatch.setattr(solver_control.time, 'monotonic', lambda: now[0])
    original = SolverControl.solve

    def solve(self, solver, model, tier):
        name = self.context['objective_names'][tier] if tier is not None else ''
        if name.startswith('fill:'):
            fill_slices.append(solver.parameters.max_time_in_seconds)
        status = original(self, solver, model, tier)
        if name == 'coverage':
            now[0] += self.search_budget
            self.search_spent = self.search_budget
        return status

    def extend(budget, spent):
        assert budget == spent == 8
        update['minutes'] = 24 / 60

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 8, search_control=lambda: update, close_search=extend)

    assert fill_slices == pytest.approx([8])
    assert result['validation']['valid']


def test_desired_coverage_keeps_the_fill_reserve(h, monkeypatch):
    data = tier_loop_data(h)
    requirement = data['shifts'][0]['type_snapshot']['definition']['requirements'][0]
    requirement.update(minimum=0, target=3, maximum=3)
    data['generation_options']['fill_tier_time_share'] = 0.5
    synthetic_fill_tiers(monkeypatch, 1)
    original, slices = SolverControl.solve, []

    def solve(self, solver, model, tier):
        status = original(self, solver, model, tier)
        if tier is not None:
            name = self.context['objective_names'][tier]
            budget = solver.parameters.max_deterministic_time
            slices.append((name, budget))
            if name == 'desired_coverage' or name.startswith('fill:'):
                self.last_solve_deterministic_time = budget
                return cp_model.FEASIBLE
        return status

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 10, deterministic=True)
    desired = [budget for name, budget in slices if name == 'desired_coverage']
    fills = [budget for name, budget in slices if name.startswith('fill:')]
    rows = {row['name']: row for row in result['objectives']}
    assert desired and sum(desired) <= 5 + 1e-6, slices
    assert fills and rows['fill:desired:synthetic-0']['search_status'] != 'NOT_RUN', result


@pytest.mark.parametrize('share', [0, 0.25, 1])
def test_configured_fill_time_share_controls_the_total_budget(h, monkeypatch, share):
    fill_budget_check(h, monkeypatch, share)


@pytest.mark.parametrize('share, fill_share, cover_time, first_limit, first_value, mode', [
    (0, 0.5, 0, 4 / 14, 3, 'fixed'),
    (0.25, 0.5, 0, 0.875, 2, 'fixed'),
    (0.5, 0.5, 0, 1.5, 2, 'fixed'),
    (0.5, 0.5, 0, 1.5, 2, 'resume'),
    (0.5, 0.5, 0, 3.0, 2, 'extend'),
    (0.5, 0.5, 6, 23 / 45, 3, 'fixed'),
    (0.5, 0, 0, 0, 3, 'fixed'),
], ids=['even', 'quarter', 'half', 'resumed', 'extend-wall-time', 'cover-uses-most-time', 'fill-disabled'])
def test_first_round_search_reserves_time_before_earlier_fill_stages(
        h, monkeypatch, share, fill_share, cover_time, first_limit, first_value, mode):
    data = tier_loop_data(h)
    data['shifts'][0]['type_snapshot']['definition']['requirements'][0].update(minimum=1, target=1)
    data['generation_options']['fill_tier_time_share'] = fill_share
    prefix = fill_priority.FIRST_TRAINEE_STAGE_PREFIX
    first_name, second_name = f'{prefix}20', f'{prefix}10'
    repeat_names = [f'fill:{stage}:{rank}' for stage in fill_priority.STAGE_ORDER for rank in range(4, 0, -1)]
    first = second = None
    fill_objectives = FillPriority.objectives
    now, update = [100.0], {}
    deterministic = mode != 'extend'
    if not deterministic:
        monkeypatch.setattr(solver_control.time, 'monotonic', lambda: now[0])

    def earlier_fills(self, stage=None):
        repeat = self.model.new_int_var(0, 1, 'earlier_fill_cost')
        self.model.add(repeat == 1)
        for fill_stage in fill_priority.STAGE_ORDER if stage is None else (stage,):
            for rank in range(1, 5):
                self.costs[fill_stage, rank].append(repeat)
        return fill_objectives(self, stage)

    def first_places(rows, allocation_order, model, editable):
        nonlocal first, second
        first = model.new_int_var(0, 3, 'first_round_high_rank')
        second = model.new_int_var(0, 4, 'first_round_low_rank')
        model.add(first >= 1)
        model.add(first + second == 5)  # Without the bound, the second stage would give up first places.
        return [(first_name, [first], 0), (second_name, [second], 0)]

    original, slices = SolverControl.solve, {}

    def spend(control, work):
        if deterministic:
            control.last_solve_deterministic_time = work
        else:
            now[0] += work
            control.search_spent += work

    def solve(self, solver, model, tier):
        name = self.context['objective_names'][tier] if tier is not None else None
        budget = (solver.parameters.max_deterministic_time if deterministic else solver.parameters.max_time_in_seconds)
        if name is not None:
            slices[name] = budget
        if name == 'coverage' or tier is None or name in repeat_names:
            model = model.clone()
            model.add(first == 3)
        if name == first_name and budget < 0.75:
            spend(self, budget)
            return cp_model.UNKNOWN
        if name == first_name:
            model = model.clone()
            model.add(first >= 2)  # A time-limited search finds 2 while 1 is still possible.
        status = original(self, solver, model, tier)
        if name == 'coverage' or tier is None:
            spend(self, cover_time if name == 'coverage' else 0)
        elif name in repeat_names or name == first_name:
            assert status == cp_model.OPTIMAL
            if mode == 'extend' and name == repeat_names[0]:
                update['minutes'] = 16 / 60
            spend(self, budget)
            return cp_model.FEASIBLE
        elif name == second_name:
            assert status == cp_model.OPTIMAL
            assert solver.value(first) == first_value
        return status

    monkeypatch.setattr(FillPriority, 'objectives', earlier_fills)
    monkeypatch.setattr(fill_priority, 'first_trainee_place_objectives', first_places)
    checkpoint = None
    if mode == 'resume':
        checkpoint = {}
        def no_incumbent(self, *args):
            self.last_solve_deterministic_time = 0
            return cp_model.UNKNOWN
        with monkeypatch.context() as paused:
            paused.setattr(SolverControl, 'solve', no_incumbent)
            trial = generate(data, 8, deterministic=True, checkpoint=checkpoint.update)
        assert trial['status'] == 'needs_more_time' and checkpoint['model']
        monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Continuation rebuilt its prepared model'))
    data['generation_options']['first_round_fill_time_share'] = share
    frozen = copy.deepcopy(data)
    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = generate(data, 8, deterministic=deterministic, resume_state=checkpoint, search_control=lambda: update)
    rows = {row['name']: row for row in result['objectives']}
    order = list(rows)

    assert order[0] == 'coverage'
    assert [name for name in order if name.startswith('fill:')] == [*repeat_names, first_name, second_name]
    assert rows['coverage']['value'] == 0 and rows['coverage']['proven_optimal']
    assert rows[first_name]['value'] == first_value and not rows[first_name]['proven_optimal']
    assert rows[second_name]['value'] == 5 - first_value
    if fill_share:
        assert slices[first_name] == pytest.approx(first_limit)
        assert rows[first_name]['search_status'] == ('FEASIBLE' if first_value == 2 else 'UNKNOWN')
        assert rows[second_name]['search_status'] == 'OPTIMAL' and rows[second_name]['proven_optimal']
    else:
        assert not any(name.startswith('fill:') for name in slices)
        assert all(rows[name]['search_status'] == 'NOT_RUN' for name in [*repeat_names, first_name, second_name])
    assert result['preparation_reused'] == (mode == 'resume')
    assert result['effective_options']['first_round_fill_time_share'] == share
    assert result['solver_status'] == 'FEASIBLE' and not result['optimality_proven']
    assert result['validation']['valid'] and data == frozen


@pytest.mark.parametrize('extend', [False, True], ids=['fixed-work', 'extend-wall-time'])
def test_first_round_search_leaves_half_the_fill_budget_for_all_candidates(h, monkeypatch, extend):
    data, _ = department(h, 7, people=6, days=2, rules='none', leave_rate=0)
    data['generation_options'] = {'shortlist_width': 1, 'first_round_fill_time_share': 0.5}
    frozen = copy.deepcopy(data)
    prefix = fill_priority.FIRST_TRAINEE_STAGE_PREFIX

    def first_places(rows, allocation_order, model, editable):
        cost = model.new_int_var(0, 1, 'trainee_cost')
        model.add(cost == 1)
        return [(f'{prefix}{rank}', [cost], 0) for rank in (3, 2, 1)]

    original, slices = SolverControl._solve_once, {'shortlist': [], 'all': []}
    now, update = [100.0], {}
    if extend:
        monkeypatch.setattr(solver_control.time, 'monotonic', lambda: now[0])

    def solve(self, solver, model, tier, *, extend_slice=True):
        if tier is not None and self.context['objective_names'][tier].startswith(prefix):
            candidates = self.context['candidates']
            if extend:
                assert not extend_slice
                budget = solver.parameters.max_time_in_seconds
                if candidates == 'shortlist' and not slices[candidates]:
                    update['minutes'] = 16 / 60
                    self.poll()
                now[0] += budget
                self.search_spent += budget
            else:
                budget = solver.parameters.max_deterministic_time
                self.last_solve_deterministic_time = budget
            slices[candidates].append(budget)
            return cp_model.UNKNOWN
        status = original(self, solver, model, tier, extend_slice=extend_slice)
        self.last_solve_deterministic_time = 0
        return status

    monkeypatch.setattr(fill_priority, 'first_trainee_place_objectives', first_places)
    monkeypatch.setattr(SolverControl, '_solve_once', solve)
    result = generate(data, 8, deterministic=not extend, search_control=lambda: update)

    assert slices['shortlist'] == pytest.approx([1, 1.5, 1.5] if extend else [1, 0.6, 0.4])
    assert slices['all'] == pytest.approx([2, 1, 1] if extend else [1, 0.5, 0.5])
    assert result['validation']['valid'] and data == frozen


@pytest.mark.parametrize('earlier_count, first_count, shortlist, share, fill_share, cover_time', [
    (12, 2, 0, 0.01, 0.5, 0),
    (1, 1, 0, 0.25, 0.5, 0),
    (1, 1, 1, 0.25, 0.5, 0),
    (0, 2, 0, 0.5, 1.0, 0),
    (0, 2, 0, 0.5, 0.5, 6),
    (12, 2, 0, 0.5, 0.5, 7),
], ids=['below-even', 'one-each', 'one-each-shortlisted', 'all-time-for-fill', 'tight-cover', 'near-exhausted-cover'])
def test_first_round_reserve_protects_trainee_and_weighted_search(
        h, monkeypatch, earlier_count, first_count, shortlist, share, fill_share, cover_time):
    if shortlist:
        data, _ = department(h, 7, people=6, days=2, rules='none', leave_rate=0)
    else:
        data = tier_loop_data(h)
        data['shifts'][0]['type_snapshot']['definition']['requirements'][0].update(minimum=1, target=1)
    synthetic_fill_tiers(monkeypatch, earlier_count)
    prefix = fill_priority.FIRST_TRAINEE_STAGE_PREFIX

    def first_places(rows, allocation_order, model, editable):
        cost = model.new_int_var(0, 1, 'trainee_cost')
        model.add(cost == 1)
        return [(f'{prefix}{rank}', [cost], 0) for rank in range(first_count, 0, -1)]

    original, slices = SolverControl.solve, {}

    def solve(self, solver, model, tier):
        name = self.context['objective_names'][tier] if tier is not None else None
        if name is not None:
            slices.setdefault(self.context['candidates'], {})[name] = solver.parameters.max_deterministic_time
        if name and name.startswith('fill:'):
            self.last_solve_deterministic_time = solver.parameters.max_deterministic_time
            return cp_model.UNKNOWN
        status = original(self, solver, model, tier)
        self.last_solve_deterministic_time = cover_time if name == 'coverage' else 0
        return status

    monkeypatch.setattr(fill_priority, 'first_trainee_place_objectives', first_places)
    monkeypatch.setattr(SolverControl, 'solve', solve)

    def run(first_round_share):
        slices.clear()
        snapshot = {**data, 'generation_options': {**data['generation_options'], 'shortlist_width': shortlist,
            'fill_tier_time_share': fill_share, 'first_round_fill_time_share': first_round_share}}
        frozen = copy.deepcopy(snapshot)
        result = generate(snapshot, 8, deterministic=True)
        assert result['validation']['valid'] and snapshot == frozen
        return result, slices.copy()

    _, baseline = run(0)
    result, reserved = run(share)
    passes = {'shortlist', 'all'} if shortlist else {'all'}
    assert set(baseline) == set(reserved) == passes
    first_names = [f'{prefix}{rank}' for rank in range(first_count, 0, -1)]
    for candidates in passes:
        for name in first_names:
            assert reserved[candidates][name] >= baseline[candidates][name] - 1e-9, (baseline, reserved)
    assert reserved['all'].get('weighted', 0) > 0, reserved
    weighted = next(row for row in result['objectives'] if row['name'] == 'weighted')
    assert weighted['search_status'] in {'OPTIMAL', 'FEASIBLE', 'UNKNOWN'}
    if cover_time == 7:
        early = [value for name, value in reserved['all'].items() if name.startswith('fill:desired:')]
        assert len(early) == earlier_count and sum(early) == pytest.approx(7 / 30)
        for name in first_names:
            assert reserved['all'][name] == pytest.approx(23 / 90)
            assert reserved['all'][name] / baseline['all'][name] == pytest.approx(23 / 6)
        assert reserved['all']['weighted'] == pytest.approx(23 / 90)


def test_first_round_fill_time_share_has_a_validated_opt_in():
    assert GenerationOptions().first_round_fill_time_share == 0
    assert GenerationOptions(first_round_fill_time_share=0.5).first_round_fill_time_share == 0.5
    for value in (-0.1, 0.51, float('inf'), float('nan')):
        with pytest.raises(ValidationError):
            GenerationOptions(first_round_fill_time_share=value)


def test_fill_tier_time_share_has_a_validated_default():
    assert GenerationOptions().fill_tier_time_share == 0.5
    for value in (0, 0.25, 1):
        assert GenerationOptions(fill_tier_time_share=value).fill_tier_time_share == value
    for value in (-0.1, 1.1, float('inf'), float('nan')):
        with pytest.raises(ValidationError):
            GenerationOptions(fill_tier_time_share=value)


def test_mandatory_fill_receipts_and_rule_off_scarce_capacity_control(h):
    desired = h.configure('assignment_types', {'name': 'Desired-only pool', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'target': 2, 'maximum': 2}]}})['record']['id']
    required = h.configure('assignment_types', {'name': 'Rule-required pool', 'starts_on': '2020-01-01',
        'definition': {'requirements': []}})['record']['id']
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'service_ids': [h.seed['services'][0]]}, 'advisory')
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'assignment_type_id': required})
    workspace = h.shift(h.workspace(), people=[], typ=desired)['workspace']
    workspace = h.shift(workspace, people=[], typ=required, service=1, location=1)['workspace']
    data = h.snapshot(workspace)
    data['people'] = {pid: data['people'][pid] for pid in h.seed['people'][:2]}
    data['generation_options'] = {'allocation_order': 'tiered', 'shortlist_width': 0}
    required_id = next(s['id'] for s in data['shifts'] if s['assignment_type_id'] == required)
    on = generate(data, 5, deterministic=True)
    off_data = copy.deepcopy(data)
    off_data['policies'] = [p for p in off_data['policies'] if p['definition']['rule']['kind'] != 'minimum_cover']
    off = generate(off_data, 5, deterministic=True)
    assert sum(row['shift_id'] == required_id for row in on['additions']) == 1, on
    assert sum(row['shift_id'] == required_id for row in off['additions']) == 0, off
    assert on['validation']['valid'] and off['validation']['valid']
    on_names = [row['name'] for row in on['objectives']]
    off_names = [row['name'] for row in off['objectives']]
    assert any(name.startswith('fill:mandatory_cover:') for name in on_names), on_names
    assert not any(name.startswith('fill:mandatory_cover:') for name in off_names), off_names
    assert max(i for i, name in enumerate(on_names) if name.startswith('fill:mandatory_cover:')) < min(
        i for i, name in enumerate(on_names) if name.startswith('fill:desired:'))


@pytest.mark.parametrize('engine,diagnostic', [(generate, False), (generate, True), (greedy_generate, False)])
@pytest.mark.parametrize('allocation_order', ['tiered', 'weighted'])
def test_short_mandatory_cover_cannot_be_traded_for_long_desired_cover(h, engine, diagnostic, allocation_order):
    desired = h.configure('assignment_types', {'name': 'Long desired cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'target': 1, 'maximum': 1}]}})['record']['id']
    required = h.configure('assignment_types', {'name': 'Short required cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': []}})['record']['id']
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'assignment_type_id': required})
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'assignment_type_id': desired}, 'advisory')
    workspace = h.shift(h.workspace(), people=[], typ=desired,
        start='2026-10-05T08:00:00+02:00', end='2026-10-05T16:00:00+02:00')['workspace']
    workspace = h.shift(workspace, people=[], typ=required, service=1, location=1,
        start='2026-10-05T10:00:00+02:00', end='2026-10-05T11:00:00+02:00')['workspace']
    data = h.snapshot(workspace)
    data['people'] = {h.seed['people'][0]: data['people'][h.seed['people'][0]]}
    data['generation_options'] = {'allocation_order': allocation_order, 'shortlist_width': 0}
    required_id = next(s['id'] for s in data['shifts'] if s['assignment_type_id'] == required)
    def run(candidate):
        frozen = copy.deepcopy(candidate)
        result = (engine(candidate, 5, deterministic=True, diagnostic_proposal=diagnostic)
                  if engine is generate else engine(candidate, 5))
        assert candidate == frozen
        return result
    on = run(data)
    off_data = copy.deepcopy(data)
    off_data['policies'] = [p for p in off_data['policies'] if p['definition']['rule']['kind'] != 'minimum_cover']
    off = run(off_data)
    assert len(off['additions']) == 1 and off['additions'][0]['shift_id'] != required_id, off
    assert len(on['additions']) == 1 and on['additions'][0]['shift_id'] == required_id, on
    if diagnostic:
        assert on['status'] == 'candidate_with_gaps' and not on['optimality_proven']


@pytest.mark.parametrize('engine,diagnostic', [(generate, False), (generate, True), (greedy_generate, False)])
def test_mandatory_minimum_allows_requested_additional_desired_cover(h, engine, diagnostic):
    duty = h.configure('assignment_types', {'name': 'Required and desired places', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'target': 2, 'maximum': 2}]}})['record']['id']
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'assignment_type_id': duty})
    h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
             {'assignment_type_id': duty}, 'advisory')
    data = h.snapshot(h.shift(h.workspace(), people=[], typ=duty)['workspace'])
    data['people'] = {pid: data['people'][pid] for pid in h.seed['people'][:2]}
    data['generation_options'] = {'allocation_order': 'tiered', 'shortlist_width': 0}
    result = (engine(data, 5, deterministic=True, diagnostic_proposal=diagnostic)
              if engine is generate else engine(data, 5))
    assert len(result['additions']) == 2 and result['validation']['valid'], result


def test_allocation_tier_ignores_other_number_fields_and_fairness(h, monkeypatch):
    from packages.domain import fairness_distribution
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_preference', 'session_priority': 1, 'priority': 100},
             {'person_id': person}, 'advisory')
    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    monkeypatch.setattr(fairness_distribution, 'marginal_priority', lambda *args: pytest.fail('fairness entered tier'))
    key = allocation_tier(data, data['shifts'][0], person)
    control = copy.deepcopy(data)
    control['policies'] = copy.deepcopy(control['policies'])
    for policy in control['policies']:
        if policy['definition']['rule']['kind'] == 'allocation_preference':
            policy['definition']['rule']['priority'] = 0
    assert key > 0 and key == allocation_tier(control, control['shifts'][0], person)
