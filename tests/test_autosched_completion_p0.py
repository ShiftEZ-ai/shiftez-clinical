"""Internal summary trials and bounded score completion preserve public solver behaviour."""
import threading
from copy import deepcopy
from types import SimpleNamespace

import pytest
from ortools.sat.python import cp_model

from packages.domain import cp_sat, generation, score, solver_control, solver_summary, validation, wish_reasons
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.solver_control import Cancelled, SolverControl
from packages.domain.validation import evaluate
from tests.test_autoschedule_budget_api import budget_h


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(solver_control.time, 'monotonic', lambda: now[0])
    return now


@pytest.mark.parametrize('allowance', [float('inf'), float('nan'), -1])
def test_completion_requires_finite_nonnegative_allowance(allowance):
    control = SolverControl()
    solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=allowance))
    with pytest.raises(ValueError, match='finite nonnegative'):
        control.solve(solver, None, None)
    assert control.completion_spent == 0


def test_completion_allowance_is_cumulative_and_separate_from_stopped_search(clock):
    updates, saved, limits = [], [], []
    control = SolverControl(updates.append, search_control=lambda: {'stop': True}, checkpoint_solution=saved.append)
    control.search_budget = control.search_spent = 3
    control.stalled, control.stall_seconds, control.first_solution_seconds = True, 1, 2
    control.phase('validation')

    def complete(seconds):
        solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=1), stop_search=lambda: None)

        def solve(model, callback):
            limits.append(solver.parameters.max_time_in_seconds)
            clock[0] += seconds
            solver.response_proto = SimpleNamespace(deterministic_time=seconds)
            return cp_model.FEASIBLE

        solver.solve = solve
        return control.solve(solver, None, None)

    assert complete(.25) == cp_model.FEASIBLE
    assert control.last_solve_deterministic_time == .25
    assert complete(.75) == cp_model.FEASIBLE
    assert control.last_solve_deterministic_time == .75
    assert complete(1) == cp_model.UNKNOWN
    assert control.last_solve_deterministic_time == 0
    assert limits == [1, .75]
    assert control.completion_budget == control.completion_spent == 1
    assert control.search_spent == 3 and control.stopped
    assert control.timings()['validation_seconds'] == 1
    assert control.timings()['search_seconds'] == 3
    assert control.stalled and control.stall_seconds == 1 and control.first_solution_seconds == 2
    assert not updates and not saved


def test_completion_watcher_enforces_cap_without_solution_callbacks(clock):
    control = SolverControl(search_control=lambda: {'stop': True})
    control.search_budget = control.search_spent = 1
    interrupted = threading.Event()
    solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=1), stop_search=interrupted.set)

    def solve(model, callback):
        callback.stop_search = interrupted.set
        callback.on_solution_callback()
        assert not interrupted.wait(.2), 'Operator stop interrupted completion before its cap'
        clock[0] += 1
        assert interrupted.wait(2), 'Completion allowance did not interrupt a solve without callbacks'
        return cp_model.UNKNOWN

    solver.solve = solve
    assert control.solve(solver, None, None) == cp_model.UNKNOWN
    assert control.completion_spent == 1 and control.search_spent == 1


def test_cancelled_stopped_search_does_not_start_completion():
    control = SolverControl(cancelled=lambda: True, search_control=lambda: {'stop': True})
    control.search_budget = 1
    solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=1),
                             solve=lambda *args: pytest.fail('Cancellation started score completion'))
    with pytest.raises(Cancelled):
        control.solve(solver, None, None)
    assert control.completion_budget is None and control.completion_spent == 0


def test_cancel_interrupts_completion_and_accounts_elapsed_time(clock):
    cancelled, interrupted = threading.Event(), threading.Event()
    control = SolverControl(cancelled=cancelled.is_set)
    control.search_budget = control.search_spent = 1
    solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=1), stop_search=interrupted.set)

    def solve(model, callback):
        clock[0] += .25
        cancelled.set()
        assert interrupted.wait(2), 'Cancellation did not interrupt score completion'
        return cp_model.UNKNOWN

    solver.solve = solve
    with pytest.raises(Cancelled):
        control.solve(solver, None, None)
    assert control.completion_spent == .25 and control.search_spent == 1


def test_zero_completion_allowance_does_not_start_native_solve():
    control = SolverControl()
    solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=0))
    assert control.solve(solver, None, None) == cp_model.UNKNOWN
    assert control.completion_spent == 0


@pytest.mark.parametrize('ending', ['ready', 'final_check', 'lease'])
def test_stop_after_score_preserves_the_same_scored_proposal(budget_h, monkeypatch, ending):
    from apps.api import models as m
    from apps.api.db import retry_write, transaction
    from apps.worker import main as worker
    from tests.test_autoschedule_budget_worker import expire
    from tests.test_generation_population import create
    from tests.test_solver_diagnostic_continuation import generation_views

    h = budget_h
    engine = h.app.state.engine
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = create(h, workspace, generation_options={'shortlist_width': 0})['id']
    generate, stage = cp_sat.generate, SolverControl.stage
    persist = worker.persist_generation_candidate
    scored = []

    def at_ready(control, name, **kwargs):
        if name != 'ready':
            return stage(control, name, **kwargs)
        scored.append(deepcopy(control.validated_result))
        if ending == 'final_check':
            stage(control, name, **kwargs)
        control.stopped = True
        control.mark_stop('operator_stop')
        control.stop_deadline = control.started
        if ending != 'final_check':
            stage(control, name, **kwargs)

    def after_commit(*args, **kwargs):
        assert persist(*args, **kwargs)
        raise SystemExit('Interrupted after committing the score')

    monkeypatch.setattr(cp_sat, 'generate', lambda data, **kwargs: generate(data, 3, deterministic=True, **kwargs))
    monkeypatch.setattr(SolverControl, 'stage', at_ready)
    if ending == 'lease':
        monkeypatch.setattr(worker, 'persist_generation_candidate', after_commit)
        with pytest.raises(SystemExit, match='after committing the score'):
            h.process_jobs(solver_workers=1)
        retry_write(engine, lambda db: expire(db, job_id))
        assert worker.claim_pending(engine, kinds=('generation',)) is None
    else:
        assert h.process_jobs(solver_workers=1)
    [candidate] = scored
    assert candidate['score_completed'] and candidate['validation']['valid'] and candidate['additions']
    for view in generation_views(h, workspace['id'], job_id):
        result = view['result']
        assert result['score_completed'] is True and result['score'] == candidate['summary']['score_saved']['score']
        assert view['solver_status'] == result['solver_status'] == candidate['weighted_status']
        assert 'checkpoint_assignments' not in result
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        for field in ('additions', 'removals', 'validation', 'optimality_proven'):
            assert row.result[field] == candidate[field]
        assert row.input_snapshot['generation_manifest']['result']['status'] == candidate['status']


@pytest.mark.parametrize('case', ['completed', 'capped', 'no_incumbent', 'cancelled'])
def test_stopped_generation_completion_status(h, clock, monkeypatch, case):
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'day'}, severity='advisory')
    workspace = h.shift(h.workspace(), people=[])['workspace']
    data = h.snapshot(workspace)
    data['generation_options'] = {'diagnostic_seconds': 1, 'shortlist_width': 0}
    before, update, controls, completions, progress = deepcopy(data), {}, [], [], []
    original = SolverControl.solve

    def solve(control, solver, model, tier):
        controls.append(control)
        if tier is None:
            completions.append(tier)
            native_solve = solver.solve

            def complete(model, callback):
                status = native_solve(model, callback)
                clock[0] += 1 if case == 'capped' else .25
                return cp_model.UNKNOWN if case == 'capped' else status

            monkeypatch.setattr(solver, 'solve', complete)
            return original(control, solver, model, tier)
        status = cp_model.UNKNOWN if case == 'no_incumbent' else original(control, solver, model, tier)
        update['stop'] = True
        update['cancel'] = case == 'cancelled'
        control.poll()
        return status

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = cp_sat.generate(data, 3, progress=progress.append, search_control=lambda: update,
                             cancelled=lambda: update.get('cancel', False))
    expected = {
        'completed': ('candidate_feasible', 'FEASIBLE', True),
        'capped': ('needs_more_time', 'UNKNOWN', False),
        'no_incumbent': ('needs_more_time', 'UNKNOWN', False),
        'cancelled': ('cancelled', 'UNKNOWN', False),
    }
    assert (result['status'], result['solver_status'], result['score_completed']) == expected[case]
    control = controls[0]
    if case in {'completed', 'capped'}:
        assert completions == [None]
        assert 0 < control.completion_spent <= control.completion_budget == 1
        if case == 'capped':
            assert control.completion_spent == control.completion_budget
    else:
        assert not completions and control.completion_spent == 0
    assert not result['optimality_proven']
    if case == 'completed':
        assert result['validation']['valid'] and result['additions']
        assert progress[-1]['stage'] == 'ready' and progress[-1]['shared_validation_passed']
        assert result['compiled_component_values'] and result['score'] is not None
        after = deepcopy(data)
        for addition in result['additions']:
            next(s for s in after['shifts'] if s['id'] == addition['shift_id'])['participants'].append(addition['participant'])
        assert result['score'] == score.schedule_score(after, evaluate(after))['score']
    else:
        assert result['additions'] == result['removals'] == []
        assert result['score'] is None and 'validation' not in result
        assert result['generation_outcome']['candidate'] == 'none'
    assert data == before


@pytest.mark.parametrize(('native_status', 'expected'), [
    (cp_model.INFEASIBLE, 'translation_error'), (cp_model.MODEL_INVALID, 'model_invalid'),
    (None, 'candidate_feasible'),
])
def test_stopped_restore_respects_native_completion_response(h, clock, monkeypatch, native_status, expected):
    from packages.domain import solver_resume
    from .test_solver_search_budget import store_checkpoints

    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    saved = []
    assert cp_sat.generate(data, 3, deterministic=True, checkpoint=store_checkpoints(saved))['validation']['valid']
    assert saved[0]['provisional'] is False
    control = SolverControl(search_control=lambda: {'stop': True})
    original = control.solve
    completions = []

    def solve(solver, model, tier):
        assert tier is None
        completions.append(tier)
        if native_status is None:
            return cp_model.UNKNOWN
        if native_status == cp_model.INFEASIBLE:
            model.add_bool_or([])
        else:
            model.proto.variables[0].domain.clear()
        status = original(solver, model, tier)
        assert status == native_status
        return status

    monkeypatch.setattr(control, 'solve', solve)
    result = cp_sat.generate(data, 3, resume_state=solver_resume.compress_state(saved[0]), _control=control)
    assert completions == [None]
    assert result['status'] == expected
    if native_status is None:
        assert result['validation']['valid'] and result['additions'] and not result['score_completed']
    else:
        assert result['search_stop']['reason'] == 'failed' and result['generation_outcome']['candidate'] == 'none'
        assert result['additions'] == result['removals'] == [] and 'validation' not in result


@pytest.fixture
def slow_default_completion(h, clock, monkeypatch):
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'day'}, severity='advisory')
    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    update, interrupted = {}, threading.Event()
    control = SolverControl(search_control=lambda: update)
    original = control.solve

    def solve(solver, model, tier):
        if tier is not None:
            status = original(solver, model, tier)
            update['stop'] = True
            return status
        assert solver.parameters.max_time_in_seconds == 60
        assert control.stop_grace_seconds == 10
        control.reserve_seconds = 2

        def slow_solve(model, callback):
            # This solve needs 11 seconds unless the controller gives it a shorter limit.
            clock[0] += min(11, solver.parameters.max_time_in_seconds)
            assert interrupted.wait(2)
            return cp_model.UNKNOWN

        simulated = SimpleNamespace(parameters=solver.parameters, solve=slow_solve, stop_search=interrupted.set)
        return original(simulated, model, tier)

    monkeypatch.setattr(control, 'solve', solve)
    return data, control


def test_slow_default_completion_preserves_stopped_incumbent(slow_default_completion):
    from packages.domain.solver_resume import compress_state
    from tests.test_generation_stop_grace import store_checkpoints

    data, control = slow_default_completion
    saved = []
    initial = cp_sat.generate(data, 3, deterministic=True, checkpoint=store_checkpoints(saved))
    assert initial['validation']['valid'] and saved[0]['provisional'] is False
    control.search_control = lambda: {'stop': True}
    result = cp_sat.generate(data, 3, _control=control, resume_state=compress_state(saved[0]))
    assert (result['status'], result['solver_status'], result['score_completed']) == ('candidate_feasible', 'FEASIBLE', False)
    assert result['validation']['valid'] and result['additions']
    assert control.completion_spent == 8


def test_slow_default_coupled_completion_preserves_stopped_incumbent(slow_default_completion, clock, monkeypatch):
    from packages.contracts.schemas import PlanningSettingsDefinition
    from packages.domain import group_generation
    from tests.test_generation_population import scope

    data, control = slow_default_completion
    data.update(planning_group_id='synthetic', lookahead=PlanningSettingsDefinition().group_lookahead,
        generation_scope=scope('person_ids', *data['people']),
        planning_population={s['id']: list(data['people']) for s in data['shifts']})

    def timed_evaluate(snapshot):
        clock[0] += 1.5
        return evaluate(snapshot)

    monkeypatch.setattr(group_generation, 'evaluate', timed_evaluate)
    result = cp_sat.generate(data, 3, _control=control)
    status = result['status'], result['solver_status'], result['score_completed']
    assert status == ('candidate_feasible', 'FEASIBLE', True), f"{len(result['additions'])} additions"
    assert result['validation']['valid'] and result['additions']
    assert result['proof_scope'] == 'coupled_completion'
    assert control.stopped and control.stop_deadline == 110
    assert control.completion_spent == 0 and clock[0] == 103
    assert result['score'] is not None


def test_summary_trials_skip_decoration_without_changing_public_reasons(h, monkeypatch):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    pid = h.seed['people'][0]
    workspace = h.shift(workspace, start='2026-10-04T09:00:00+03:00',
                        end='2026-10-04T13:00:00+03:00', people=[pid])['workspace']
    source = h.snapshot(workspace)
    source['people'] = {pid: source['people'][pid]}
    public_validation = evaluate(source)
    public_before = deepcopy(public_validation)
    evidence = [candidate_evidence(source, pid, shift) for shift in source['shifts']]
    calls = []

    def rich(data, **kwargs):
        return evaluate(data, **{**kwargs, 'explain_findings': True})

    monkeypatch.setattr(solver_summary, 'evaluate', rich)
    expected = solver_summary.summarise(source, public_validation, evidence, set(source['focus_ids']))

    def internal(data, **kwargs):
        calls.append(kwargs.get('explain_findings'))
        return evaluate(data, **kwargs)

    monkeypatch.setattr(solver_summary, 'evaluate', internal)
    actual = solver_summary.summarise(source, public_validation, evidence, set(source['focus_ids']))
    assert calls and all(flag is False for flag in calls)
    assert actual == expected
    assert any(row['code'] == 'TIME_OVERLAP' for row in actual['open_places'][0]['people'])
    assert public_validation == public_before


def test_greedy_trials_skip_decoration_and_keep_public_validation(h, monkeypatch):
    source = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    original, calls = generation.evaluate, []

    def rich(data, **kwargs):
        return original(data, **{**kwargs, 'explain_findings': True})

    monkeypatch.setattr(generation, 'evaluate', rich)
    expected = generation.generate(source, 5)

    def internal(data, **kwargs):
        calls.append(kwargs.get('explain_findings', True))
        return original(data, **kwargs)

    monkeypatch.setattr(generation, 'evaluate', internal)
    actual = generation.generate(source, 5)
    assert False in calls and calls[-1] is True
    assert actual['status'] == expected['status']
    assert actual['additions'] == expected['additions']
    assert actual['validation'] == expected['validation']


def test_wish_trial_skips_decoration_without_changing_rule_reason(h, monkeypatch):
    from tests.test_staff_wishes import wish

    pid = h.seed['people'][0]
    rule = h.policy({'kind': 'min_rest', 'hours': 24})
    wish(h, '2026-10-05', kind='prefer_on')
    workspace = h.shift(h.workspace(), people=[pid])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+03:00',
                        end='2026-10-05T12:00:00+03:00', people=[])['workspace']
    source = h.snapshot(workspace)
    public_validation = evaluate(source)
    original, calls = validation.evaluate, []

    def rich(data, **kwargs):
        return original(data, **{**kwargs, 'explain_findings': True})

    monkeypatch.setattr(validation, 'evaluate', rich)
    expected = wish_reasons.declined_wishes(source, public_validation)

    def internal(data, **kwargs):
        calls.append(kwargs.get('explain_findings'))
        return original(data, **kwargs)

    monkeypatch.setattr(validation, 'evaluate', internal)
    actual = wish_reasons.declined_wishes(source, public_validation)
    assert calls and all(flag is False for flag in calls)
    assert actual == expected
    reason = actual[0]['reasons'][0]
    assert reason['code'] == 'MIN_REST' and reason['rule_id'] == rule['id']
