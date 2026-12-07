"""Proposal retention uses the shared, deadline-bounded infeasibility confirmation."""
import copy
import json
import math
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from ortools.sat.python import cp_model

from apps.api.settings import Settings
from packages.contracts.schemas import TypeDefinition
from packages.domain import cp_sat, proposal_reconciliation, solver_control
from packages.domain.proposal_reconciliation import comparison, overlay, reconcile, retain_bundles
from packages.domain.solver_control import SolverControl, TimeLimit
from packages.domain.validation import evaluate
from tests.scheduler_departments import department


def test_transient_overlay_keeps_promoted_assignment_revision(h):
    data = h.snapshot(h.shift(h.workspace())['workspace'])
    [shift] = data['shifts']
    [original] = shift['participants']
    original.update(fixed=True, team_lead=False, revision=3)
    proposal = {
        'additions': [{'shift_id': shift['id'], 'participant': {**original, 'team_lead': True}}],
        'removals': [{'shift_id': shift['id'], 'assignment_id': original['id'], 'person_id': original['person_id']}],
    }

    repair = overlay(data, proposal, [0], [0], transient=True)

    [repaired_shift] = repair['shifts']
    [promoted] = repaired_shift['participants']
    assert (promoted['id'], promoted['team_lead'], promoted['revision']) == (original['id'], True, 3)
    assert repaired_shift['revision'] == shift['revision']
    assert repair['workspace']['content_revision'] == data['workspace']['content_revision']
    assert repair['fingerprint'] == data['fingerprint']
    assert not original['team_lead']


@pytest.fixture
def retention(h):
    current = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    shift = current['shifts'][0]
    result = {'additions': [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}], 'removals': []}
    bundles = {'addition:0': {'shift_id': shift['id'], 'addition_indexes': [0], 'removal_indexes': []}}
    return current, result, bundles


@pytest.mark.parametrize('percent', [-1, 0, 100, 101, False, True, 1.0, '20', None])
def test_retention_rejects_invalid_subset_search_percent(monkeypatch, percent):
    def unexpected_search(*args):
        pytest.fail('An invalid subset search percentage reached the solver')

    monkeypatch.setattr(proposal_reconciliation, '_retain_bundles', unexpected_search)
    with pytest.raises(ValueError, match='subset_search_percent must be an integer from 1 to 99'):
        retain_bundles({}, {}, {}, subset_search_percent=percent)


@pytest.mark.parametrize(('percent', 'baseline_seconds'), [(1, 49.5), (99, 0.5)])
def test_retention_accepts_subset_search_percent_boundaries(monkeypatch, percent, baseline_seconds):
    def retain(current, result, bundles, control, options, deadline):
        assert deadline - control.started == pytest.approx(50)
        assert control.deadline - control.started == pytest.approx(baseline_seconds)
        return [], True, 'OPTIMAL'

    monkeypatch.setattr(proposal_reconciliation, '_retain_bundles', retain)
    current = {'generation_options': {'diagnostic_seconds': 50}}
    selected, optimal, status, _ = retain_bundles(current, {}, {}, subset_search_percent=percent)
    assert (selected, optimal, status) == ([], True, 'OPTIMAL')


@pytest.mark.parametrize('phase', ['baseline', 'maximize'])
@pytest.mark.parametrize('confirmed', [cp_model.FEASIBLE, cp_model.OPTIMAL])
def test_retention_confirms_false_presolve_infeasibility(retention, monkeypatch, phase, confirmed):
    native, calls = cp_model.CpSolver.solve, []
    false_call = 0 if phase == 'baseline' else 1

    def solve(solver, model, callback=None):
        calls.append((solver.parameters.cp_model_presolve, solver.parameters.max_time_in_seconds))
        assert solver.parameters.num_search_workers == 1
        if len(calls) == false_call + 1:
            impossible = model.clone()
            impossible.add(False)
            return native(solver, impossible, callback)
        status = native(solver, model, callback)
        assert status == cp_model.OPTIMAL
        return confirmed if not solver.parameters.cp_model_presolve else status

    monkeypatch.setattr(cp_model.CpSolver, 'solve', solve)
    before = copy.deepcopy(retention)
    selected, optimal, status, _ = retain_bundles(*retention, subset_search_percent=20)
    assert retention == before
    assert status != 'INFEASIBLE'
    assert [presolve for presolve, _ in calls] == (
        [True, False] if phase == 'baseline' and confirmed == cp_model.FEASIBLE else
        [True, False, True] if phase == 'baseline' else [True, True, False])
    assert 0 < calls[false_call + 1][1] <= calls[false_call][1]
    if phase == 'baseline' and confirmed == cp_model.FEASIBLE:
        assert (selected, optimal, status) == ([], False, 'FEASIBLE')
    else:
        assert selected == ['addition:0']
        assert optimal == (confirmed == cp_model.OPTIMAL)
        assert status == confirmed.name


@pytest.mark.parametrize('phase', ['baseline', 'maximize'])
def test_retention_deadline_commits_nothing(retention, monkeypatch, phase):
    original, calls = SolverControl.solve, []

    def solve(control, solver, model, tier):
        calls.append(tier)
        assert tier == 'diagnostics'
        if len(calls) == (1 if phase == 'baseline' else 2):
            raise TimeLimit()
        return original(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    selected, optimal, status, _ = retain_bundles(*retention, subset_search_percent=20)
    assert (selected, optimal, status) == ([], False, 'UNKNOWN')


@pytest.mark.parametrize(('baseline_seconds', 'subset_allowance'), [(4.875, 4.125), (5, 4)])
def test_slow_baseline_leaves_time_for_a_verified_subset(h, monkeypatch, baseline_seconds, subset_allowance):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+03:00', end='2026-10-05T12:00:00+03:00',
                        people=[])['workspace']
    current = h.snapshot(workspace)
    current['generation_options'] = {'diagnostic_seconds': 10}
    additions = [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}
        for shift in sorted(current['shifts'], key=lambda shift: shift['start'])]
    first = additions[0]['participant']
    current['availability'].append({'id': str(uuid4()), 'kind': 'recorded_leave', **first})
    before = copy.deepcopy(current)
    proposal = {'additions': additions, 'removals': []}
    wall = 0.0
    allowances = []
    native = cp_model.CpSolver.solve
    # Time advances only at the two attempted native solves. No sleep or real-clock threshold.
    monkeypatch.setattr(solver_control, 'time', SimpleNamespace(monotonic=lambda: wall))
    monkeypatch.setattr(cp_sat, 'validation_reserve', lambda *args: 1)

    def solve(solver, model, callback=None):
        nonlocal wall
        allowance = solver.parameters.max_time_in_seconds
        allowances.append(allowance)
        if len(allowances) == 1:
            wall += baseline_seconds
        elif allowance < 4:
            return cp_model.UNKNOWN
        else:
            wall += 0.25
        return native(solver, model, callback)

    monkeypatch.setattr(cp_model.CpSolver, 'solve', solve)
    plan = reconcile(current, current, proposal, [0, 1], [], subset_search_percent=40)

    assert allowances == [5, subset_allowance]
    assert plan['status'] == 'partial'
    assert plan['solver_status'] == 'OPTIMAL'
    assert plan['addition_indexes'] == [1]
    assert comparison(evaluate(before), evaluate(plan['data']))['no_new_problems']
    assert not plan['reconciliation_allowance_exhausted']
    assert plan['retention_phase_timings'] == {
        'preparation_seconds': 0, 'baseline_seconds': baseline_seconds, 'subset_search_seconds': 0.25}
    assert current == before


def test_department_month_reconciles_conflicting_proposal_with_reserved_search(h, request, monkeypatch):
    current, info = department(h, 7, people=150, days=28, rules='none', leave_rate=0, clinics=9)
    current['generation_options'] = {'diagnostic_seconds': 60}
    definition = TypeDefinition(requirements=[{'minimum': 0, 'maximum': 1}]).model_dump(mode='json')
    for duty_type in info['types'].values():
        current['types'][duty_type]['definition'] = definition
    for shift in current['shifts']:
        shift['type_snapshot']['definition'] = definition
    morning_by_day = {}
    for shift in current['shifts']:
        if shift['assignment_type_id'] == info['types']['am']:
            morning_by_day.setdefault(shift['start'][:10], []).append(shift)
    additions = [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}
        for shifts in morning_by_day.values() for shift in shifts[:2]]
    proposal = {'additions': additions, 'removals': []}
    indexes = list(range(len(additions)))
    assert len(current['people']) == 150 and len(current['shifts']) == 532
    assert len(indexes) == 56
    assert evaluate(current)['valid']
    assert not evaluate(overlay(current, proposal, indexes, []))['valid']
    before = copy.deepcopy(current)
    allowances = []
    native = SolverControl.solve

    def solve(control, solver, model, tier):
        allowances.append({'seconds': control.diagnostic_deadline - time.monotonic(),
                           'deadline_offset_seconds': control.diagnostic_deadline - control.started})
        return native(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    plan = reconcile(current, current, proposal, indexes, [], subset_search_percent=20)
    timings = plan['retention_phase_timings']
    evidence = {'people': len(current['people']), 'sessions': len(current['shifts']), 'proposed_edits': len(indexes),
                'solver_status': plan['solver_status'], 'retained_edits': len(plan['addition_indexes']),
                'phase_timings': timings, 'solve_allowances': allowances}
    request.node.user_properties.append(('proposal_reconciliation_performance', json.dumps(evidence)))
    print('proposal reconciliation performance', evidence)

    baseline, subset = allowances
    assert subset['deadline_offset_seconds'] - baseline['deadline_offset_seconds'] == pytest.approx(60 * 0.20)
    assert timings.keys() == {'preparation_seconds', 'baseline_seconds', 'subset_search_seconds'}
    # A phase can start and finish on the same clock tick.
    assert all(math.isfinite(elapsed) and elapsed >= 0 for elapsed in timings.values())
    assert plan['status'] == 'partial'
    assert plan['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    assert not plan['reconciliation_allowance_exhausted']
    kept = plan['addition_indexes']
    assert len(kept) == len(morning_by_day)
    assert len({additions[i]['participant']['start'][:10] for i in kept}) == len(kept)
    assert plan['validation']['valid'] and evaluate(plan['data'])['valid']
    assert current == before


@pytest.mark.parametrize('value', ['0', '37', '100'])
def test_proposal_subset_search_setting_reads_and_validates_environment(monkeypatch, value):
    monkeypatch.setenv('ROTA_PROPOSAL_SUBSET_SEARCH_PERCENT', value)
    settings = Settings.from_env()
    assert settings.proposal_subset_search_percent == int(value)
    if value == '37':
        settings.check(require_authentication=False)
    else:
        with pytest.raises(RuntimeError, match='ROTA_PROPOSAL_SUBSET_SEARCH_PERCENT'):
            settings.check(require_authentication=False)
