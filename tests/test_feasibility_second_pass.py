"""Only a timed-out phase gets one longer, frozen feasibility attempt."""
from copy import deepcopy
from dataclasses import replace

import pytest
from ortools.sat.python import cp_model

from apps.api.main import create_app
from apps.api.settings import Settings
from packages.domain import cp_sat, feasibility, solver_resume
from packages.domain.solver_control import SolverControl, TimeLimit


def snapshot(**fields):
    data = {'workspace': {'status': 'draft'}, 'shifts': [], 'focus_ids': [], 'people': {}, 'policies': []}
    return {'baseline': data, 'proposed': deepcopy(data), 'bindings': [], 'fingerprint': 'same-inputs',
            'check_seconds': 10, 'second_pass_seconds': 70, **fields}


@pytest.mark.parametrize('second_status', ['candidate_feasible', 'unknown_time_limit', 'requirements_conflict', 'cancelled'])
def test_unknown_gets_exactly_one_longer_attempt_and_keeps_literal_status(monkeypatch, second_status):
    calls = []
    def generate(data, seconds, **kwargs):
        calls.append((seconds, kwargs['workers'], kwargs['feasibility_only']))
        status = 'unknown_time_limit' if seconds == 10 else second_status
        return {'status': status, 'solver_status': {'candidate_feasible': 'FEASIBLE',
            'requirements_conflict': 'INFEASIBLE'}.get(status, 'UNKNOWN'),
            'candidate_evidence': [], 'diagnostics': [{'code': 'PROVEN_CONFLICT'}] if status == 'requirements_conflict' else [],
            'additions': ['not-applicable'], 'removals': ['not-applicable'], 'optimality_proven': False}
    monkeypatch.setattr(feasibility, 'generate', generate)
    monkeypatch.setattr(feasibility, 'evaluate', lambda data: {'findings': []})
    result = feasibility.check(snapshot())
    assert calls == [(10, 1, True), (70, 1, True)] * (1 if second_status == 'cancelled' else 2)
    assert result['status'] == {'candidate_feasible': 'feasible', 'requirements_conflict': 'requirements_conflict',
                               'unknown_time_limit': 'inconclusive', 'cancelled': 'cancelled'}[second_status]
    if second_status != 'cancelled':
        assert result['comparison_complete'] is (second_status != 'unknown_time_limit')
        assert result['full_feasibility_established'] is (second_status == 'candidate_feasible')
    for check in result['checks'].values():
        assert [a['limit_seconds'] for a in check['search_attempts']] == [10, 70]
        assert check['search_attempts'][0]['solver_status'] == 'UNKNOWN'
        assert check['search_attempts'][-1]['status'] == second_status
        assert not check['optimality_proven']
        assert 'additions' not in check and 'removals' not in check


@pytest.mark.parametrize('status', ['candidate_feasible', 'requirements_conflict', 'invalid_inputs', 'model_invalid', 'cancelled'])
def test_other_outcomes_never_get_a_second_attempt(monkeypatch, status):
    calls = []
    def generate(data, seconds, **kwargs):
        calls.append(seconds)
        return {'status': status, 'candidate_evidence': [], 'diagnostics': []}
    monkeypatch.setattr(feasibility, 'generate', generate)
    monkeypatch.setattr(feasibility, 'evaluate', lambda data: {'findings': []})
    feasibility.check(snapshot())
    assert calls == [10] * (1 if status == 'cancelled' else 2)


def test_legacy_frozen_job_keeps_its_original_single_pass_budget(monkeypatch):
    calls = []
    monkeypatch.setattr(feasibility, 'generate', lambda data, seconds, **kwargs:
        calls.append(seconds) or {'status': 'unknown_time_limit'})
    legacy = snapshot()
    del legacy['second_pass_seconds']
    result = feasibility.check(legacy)
    assert calls == [10, 10] and not result['comparison_complete']


@pytest.mark.parametrize('value', [0, 601])
def test_second_pass_setting_rejects_unbounded_or_empty_limits(value):
    with pytest.raises(RuntimeError, match='ROTA_FEASIBILITY_SECOND_PASS_SECONDS'):
        replace(Settings(environment='test'), feasibility_second_pass_seconds=value).check(require_authentication=False)


def test_second_pass_setting_reads_environment(monkeypatch):
    monkeypatch.setenv('ROTA_FEASIBILITY_SECOND_PASS_SECONDS', '90')
    assert Settings.from_env().feasibility_second_pass_seconds == 90


@pytest.mark.parametrize('first,expected', [(10, 90), (60, 120)])
def test_new_job_freezes_setting_with_a_strictly_longer_budget(h, first, expected):
    from apps.api import models as m
    from apps.api.db import transaction
    h.settings = replace(h.settings, feasibility_second_pass_seconds=90)
    h.app = create_app(h.settings, engine=h.app.state.engine)
    workspace = h.workspace()
    job = h.command('coordinator', 'job.create', {'kind': 'feasibility', 'workspace_id': workspace['id'],
        'check_seconds': first}, revision=workspace['revision'])['job']
    with transaction(h.app.state.engine) as db:
        frozen = db.get(m.Job, job['id']).input_snapshot
        assert frozen['second_pass_seconds'] == expected
        assert frozen['check_seconds'] == first


# The longer attempt reuses the timed-out attempt's prepared model.
FIRST, SECOND = 10, 70


def department_check(h, *, people=8, days=3, clinics=1, options=None):
    """Unchanged rules on a synthetic department with one mandatory safety rule."""
    from tests.scheduler_departments import department
    h.policy({'kind': 'min_rest', 'hours': 11})
    data, _ = department(h, 7, people=people, days=days, rules='none', leave_rate=0, clinics=clinics)
    if options:
        data['generation_options'] = {**data.get('generation_options', {}), **options}
    return snapshot(baseline=data, proposed=deepcopy(data), fingerprint=data['fingerprint'],
                    check_seconds=FIRST, second_pass_seconds=SECOND)


def first_pass_unknown(monkeypatch, longer=None):
    """Searches within the first budget end UNKNOWN; the longer attempt searches for real unless `longer` replaces it."""
    original = SolverControl.solve

    def solve(control, solver, model, tier):
        if control.search_budget <= FIRST:
            return cp_model.UNKNOWN
        return (longer or original)(control, solver, model, tier)
    monkeypatch.setattr(SolverControl, 'solve', solve)


def spy(monkeypatch, module, name, before=None):
    calls, original = [], getattr(module, name)

    def wrapper(*args, **kwargs):
        calls.append(kwargs)
        if before:
            before(len(calls))
        return original(*args, **kwargs)
    monkeypatch.setattr(module, name, wrapper)
    return calls


def phase_caches(monkeypatch, after=None):
    caches, original = [], feasibility.generate

    def generate(data, seconds, **kwargs):
        caches.append(kwargs.get('_prepared_cache'))
        result = original(data, seconds, **kwargs)
        if after:
            after(len(caches))
        return result
    monkeypatch.setattr(feasibility, 'generate', generate)
    return caches


def pinned(model):
    return sum(list(variable.domain) == [0, 0] for variable in model.proto.variables)


def test_timed_out_phase_prepares_once_and_records_separate_timings(h, monkeypatch):
    frozen = department_check(h)
    first_pass_unknown(monkeypatch)
    prepared = spy(monkeypatch, cp_sat, '_prepare')
    evidence = spy(monkeypatch, cp_sat, 'candidate_evidence')
    single = feasibility.check({**deepcopy(frozen), 'second_pass_seconds': None})
    assert single['status'] == 'inconclusive' and len(prepared) == 2 and evidence
    one_attempt = len(evidence)
    prepared.clear()
    evidence.clear()

    result = feasibility.check(deepcopy(frozen))
    assert result['status'] == 'feasible' and result['comparison_complete'], result
    # One preparation and one candidate-evidence pass per phase, exactly as a single attempt.
    assert len(prepared) == 2 and len(evidence) == one_attempt
    for check in result['checks'].values():
        first, second = check['search_attempts']
        assert (first['limit_seconds'], first['status'], first['solver_status'], first['preparation_reused']) == (
            FIRST, 'unknown_time_limit', 'UNKNOWN', False)
        assert (second['limit_seconds'], second['status'], second['preparation_reused']) == (
            SECOND, 'candidate_feasible', True)
        # CP-SAT status stays verbatim: the receipt reports what the longer search proved.
        assert second['solver_status'] in {'OPTIMAL', 'FEASIBLE'} and check['solver_status'] == second['solver_status']
        # Each attempt reports the solver's own measured split, never the missing-value default.
        assert all(isinstance(a[name], float) and a[name] >= 0
                   for a in (first, second) for name in ('preparation_seconds', 'search_seconds'))
        timings = check['phase_timings']
        assert timings['preparation_seconds'] == pytest.approx(first['preparation_seconds'] + second['preparation_seconds'])
        assert timings['search_seconds'] == pytest.approx(first['search_seconds'] + second['search_seconds'])
        assert 'validation_seconds' in timings


def test_department_scale_check_prepares_each_phase_once(h, monkeypatch):
    from packages.domain.candidate_evidence import focused_candidate_people
    frozen = department_check(h, people=50, days=27, clinics=9)
    assert len(frozen['baseline']['focus_ids']) >= 500
    first_pass_unknown(monkeypatch, longer=lambda *args: cp_model.UNKNOWN)
    prepared = spy(monkeypatch, cp_sat, '_prepare')
    result = feasibility.check(deepcopy(frozen))
    assert len(prepared) == 2
    data = frozen['baseline']
    expected = {(shift['id'], pid) for shift in data['shifts'] for pid in focused_candidate_people(data, shift)}
    for check in result['checks'].values():
        first, second = check['search_attempts']
        assert [first['solver_status'], second['solver_status']] == ['UNKNOWN', 'UNKNOWN']
        assert not first['preparation_reused'] and second['preparation_reused']
        rows = check['candidate_evidence']
        assert {(row['shift_id'], row['person_id']) for row in rows} == expected and len(rows) == len(expected)


def test_longer_attempt_never_sees_first_attempt_shortlist(h, monkeypatch):
    frozen = department_check(h, options={'shortlist_width': 1})
    entries, left = [], []
    original_search, original_solve = cp_sat._search, SolverControl.solve

    def search(*args, **kwargs):
        entries.append((str(kwargs['model'].proto), pinned(kwargs['model'])))
        return original_search(*args, **kwargs)

    def solve(control, solver, model, tier):
        if control.search_budget <= FIRST:
            # Time runs out inside the shortlist pass, with every other candidate pinned to "not assigned".
            assert control.context['candidates'] == 'shortlist'
            left.append((str(model.proto), pinned(model)))
            raise TimeLimit()
        return original_solve(control, solver, model, tier)
    monkeypatch.setattr(cp_sat, '_search', search)
    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = feasibility.check(deepcopy(frozen))
    assert len(entries) == 4 and len(left) == 2
    for phase in range(2):
        (first, first_pinned), (second, second_pinned) = entries[2 * phase:2 * phase + 2]
        assert left[phase][1] > first_pinned  # the timed-out pass left shortlist domains in the live model
        assert (second, second_pinned) == (first, first_pinned)  # the longer pass searches the clean preparation
    assert result['status'] == 'feasible', result
    for check in result['checks'].values():
        assert [a['preparation_reused'] for a in check['search_attempts']] == [False, True]


@pytest.fixture
def key_inputs():
    return {'organisation': {'id': 'organisation-a', 'timezone': 'UTC'}, 'department': {'id': 'department-a'},
            'workspace': {'id': 'rota-a', 'department_id': 'department-a', 'status': 'draft'},
            'fingerprint': 'same-inputs', 'shifts': [{'id': 'session-1', 'start': '2026-10-05T08:00:00+00:00'}],
            'policies': [{'id': 'rule-1', 'definition': {'rule': {'kind': 'min_rest', 'hours': 11}}}],
            'availability': [], '_current_safety_scope_inputs': {'rule-1': ['scope-a']},
            '_duty_capabilities': {'type-a': ['skill-a']}}


def preparation_key(data, feasibility_only=True, **options):
    from packages.contracts.schemas import GenerationOptions
    return solver_resume.in_memory_preparation_key(
        data, GenerationOptions.model_validate(options), feasibility_only, False)


@pytest.mark.parametrize('change', [
    lambda data, patch: data['shifts'][0].update(start='2026-10-05T09:00:00+00:00'),
    lambda data, patch: data['policies'][0]['definition']['rule'].update(hours=12),
    lambda data, patch: data['availability'].append({'id': 'leave-1', 'person_id': 'person-1'}),
    lambda data, patch: {'shortlist_width': 1},
    lambda data, patch: {'mode': 'rebalance'},
    lambda data, patch: {'feasibility_only': False},
    lambda data, patch: patch.setattr(solver_resume, 'COMPILER_VERSION', 'other-compiler'),
    lambda data, patch: patch.setattr(solver_resume, 'solver_version', 'other-solver'),
    lambda data, patch: patch.setattr(solver_resume, 'PREPARATION_FORMAT', solver_resume.PREPARATION_FORMAT + 1),
    lambda data, patch: data['_current_safety_scope_inputs'].update({'rule-1': ['scope-b']}),
    lambda data, patch: data['_duty_capabilities'].update({'type-a': []}),
    lambda data, patch: data['organisation'].update(id='organisation-b'),
    lambda data, patch: data['department'].update(id='department-b'),
    lambda data, patch: data['workspace'].update(id='rota-b'),
], ids=['session', 'rule', 'availability', 'shortlist', 'mode', 'strict-mode', 'compiler', 'solver', 'format',
        'safety-scope', 'duty-capabilities', 'organisation', 'department', 'rota'])
def test_any_changed_input_setting_version_or_tenant_changes_the_preparation_key(key_inputs, monkeypatch, change):
    before = preparation_key(deepcopy(key_inputs))
    assert before is not None and before == preparation_key(deepcopy(key_inputs))
    changed = deepcopy(key_inputs)
    options = change(changed, monkeypatch) or {}
    assert preparation_key(changed, **options) != before


def test_preparation_key_ignores_runtime_settings_and_transient_caches_and_scopes_tenants(key_inputs):
    before = preparation_key(deepcopy(key_inputs))
    assert preparation_key({**deepcopy(key_inputs), '_policy_applies_cache': {'any': True}},
                           search_minutes=3, on_conflict='continue_flagged') == before
    # The tenant scope is explicit even when two tenants' synthetic inputs digest the same.
    assert before[:3] == ('organisation-a', 'department-a', 'rota-a')
    without_department = {**deepcopy(key_inputs), 'department': {}}
    assert preparation_key(without_department)[1] == 'department-a'
    # A private input that cannot be stated exactly disables reuse instead of risking a false match.
    assert preparation_key({**deepcopy(key_inputs), '_live_zero': {('a', 'b'): 1}}) is None
    assert preparation_key({**deepcopy(key_inputs), '_live_zero': {'b', 'a'}}) == preparation_key(
        {**deepcopy(key_inputs), '_live_zero': {'a', 'b'}})


def test_changed_inputs_or_tenant_never_reuse_a_kept_preparation(h, monkeypatch):
    data = department_check(h)['baseline']
    monkeypatch.setattr(SolverControl, 'solve', lambda *args: cp_model.UNKNOWN)
    prepared = spy(monkeypatch, cp_sat, '_prepare')
    cache = {}
    first = cp_sat.generate(deepcopy(data), FIRST, feasibility_only=True, _prepared_cache=cache)
    assert first['status'] == 'unknown_time_limit' and not first['preparation_reused'] and len(cache) == 1
    again = cp_sat.generate(deepcopy(data), SECOND, feasibility_only=True, _prepared_cache=cache)
    assert again['preparation_reused'] and len(prepared) == 1 and len(cache) == 1

    def rest_hours(changed):
        next(p for p in changed['policies'] if p['definition']['rule']['kind'] == 'min_rest')[
            'definition']['rule']['hours'] = 12
    changes = [lambda changed: changed['organisation'].update(id='another-organisation'),
               lambda changed: changed['workspace'].update(id='another-rota'),
               rest_hours,
               lambda changed: changed.update(generation_options={**changed.get('generation_options', {}),
                                                                  'shortlist_width': 1})]
    for change in changes:
        changed = deepcopy(data)
        change(changed)
        result = cp_sat.generate(changed, SECOND, feasibility_only=True, _prepared_cache=cache)
        assert result['status'] == 'unknown_time_limit' and not result['preparation_reused']
    assert len(prepared) == 1 + len(changes)


def test_a_found_schedule_is_never_kept_for_reuse(h):
    data = department_check(h)['baseline']
    cache = {}
    result = cp_sat.generate(deepcopy(data), SECOND, feasibility_only=True, _prepared_cache=cache)
    assert result['status'] == 'candidate_feasible' and not cache


def test_phases_never_share_a_preparation_and_leave_nothing_behind(h, monkeypatch):
    frozen = department_check(h)  # baseline and proposed have identical inputs
    first_pass_unknown(monkeypatch)
    prepared = spy(monkeypatch, cp_sat, '_prepare')
    caches = phase_caches(monkeypatch)
    result = feasibility.check(deepcopy(frozen))
    assert result['status'] == 'feasible'
    assert len(prepared) == 2  # proposed never reuses the baseline preparation
    assert len(caches) == 4 and caches[0] is caches[1] and caches[2] is caches[3] and caches[0] is not caches[2]
    assert all(cache == {} for cache in caches)


def test_phase_cache_is_cleared_when_an_attempt_fails(monkeypatch):
    caches = []

    def generate(data, seconds, **kwargs):
        kwargs['_prepared_cache']['kept'] = object()
        caches.append(kwargs['_prepared_cache'])
        if seconds == 70:
            raise RuntimeError('Solver failed')
        return {'status': 'unknown_time_limit'}
    monkeypatch.setattr(feasibility, 'generate', generate)
    with pytest.raises(RuntimeError):
        feasibility.check(snapshot())
    assert len(caches) == 2 and caches[0] is caches[1] and caches[0] == {}


@pytest.mark.parametrize('second_pass', [None, 10, 5])
def test_no_cache_without_a_longer_attempt(monkeypatch, second_pass):
    calls = []
    monkeypatch.setattr(feasibility, 'generate', lambda data, seconds, **kwargs:
                        calls.append(kwargs) or {'status': 'unknown_time_limit'})
    feasibility.check(snapshot(second_pass_seconds=second_pass))
    assert len(calls) == 2 and all('_prepared_cache' not in kwargs for kwargs in calls)


@pytest.mark.parametrize('status', ['draft', 'published'])
def test_reuse_leaves_the_caller_snapshot_unchanged(h, monkeypatch, status):
    frozen = department_check(h)
    for phase in ('baseline', 'proposed'):
        frozen[phase]['workspace'] = {**frozen[phase]['workspace'], 'status': status}
    first_pass_unknown(monkeypatch)
    before = deepcopy(frozen)
    result = feasibility.check(frozen)
    assert frozen == before
    if status == 'draft':
        assert all(check['search_attempts'][-1]['preparation_reused'] for check in result['checks'].values())


@pytest.mark.parametrize('when', ['first_search', 'between_attempts', 'restore'])
def test_cancellation_never_searches_again(h, monkeypatch, when):
    frozen = department_check(h)
    cancel = []
    original_solve = SolverControl.solve

    def solve(control, solver, model, tier):
        if control.search_budget <= FIRST:
            if when == 'first_search':
                cancel.append(True)
            return cp_model.UNKNOWN
        return original_solve(control, solver, model, tier)
    monkeypatch.setattr(SolverControl, 'solve', solve)
    searches = spy(monkeypatch, cp_sat, '_search')
    reuses = spy(monkeypatch, cp_sat, '_reuse_preparation')
    spy(monkeypatch, solver_resume, 'in_memory_preparation_key',
        before=lambda count: when == 'restore' and count == 2 and cancel.append(True))
    caches = phase_caches(monkeypatch, after=lambda count: when == 'between_attempts' and cancel.append(True))
    result = feasibility.check(deepcopy(frozen), cancelled=lambda: bool(cancel))
    assert result['status'] == 'cancelled' and list(result['checks']) == ['baseline']
    attempts = result['checks']['baseline']['search_attempts']
    assert [a['status'] for a in attempts] == (['cancelled'] if when == 'first_search'
                                               else ['unknown_time_limit', 'cancelled'])
    assert len(searches) == 1  # the longer attempt never searched
    assert len(reuses) == (when == 'restore')
    assert all(cache == {} for cache in caches)


@pytest.mark.parametrize('longer', ['solved', 'unknown'])
def test_reused_preparation_keeps_safety_activation_gates(h, monkeypatch, longer):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.errors import Problem
    from apps.api.services.job_reads import full_job_result
    from apps.worker.main import process_one
    from tests.test_contextual_feasibility import activate, use_checked_activation
    use_checked_activation(h)
    w = h.shift(h.workspace(), people=[])['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Rest between duties', 'owner': 'FM coordinator', 'source': 'Constructed reuse regression',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'min_rest', 'hours': 12}}})['record']
    first_pass_unknown(monkeypatch, longer=None if longer == 'solved' else lambda *args: cp_model.UNKNOWN)
    prepared = spy(monkeypatch, cp_sat, '_prepare')

    def checked(workspace):
        job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
            'check_seconds': FIRST, 'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
            revision=workspace['revision'])['job']
        prepared.clear()
        assert process_one(h.app.state.engine)
        with transaction(h.app.state.engine) as db:
            stored = db.get(m.Job, job['id'])
            assert stored.status == 'succeeded', stored.error_code
            second_pass = stored.input_snapshot['second_pass_seconds']
            result = full_job_result(db, stored)
        assert len(prepared) == 2
        for check in result['checks'].values():
            first, second = check['search_attempts']
            assert first['solver_status'] == 'UNKNOWN'
            assert [first['limit_seconds'], second['limit_seconds']] == [FIRST, second_pass]
            assert [first['preparation_reused'], second['preparation_reused']] == [False, True]
            assert check['solver_status'] == second['solver_status']
        return job, result

    job, result = checked(w)
    if longer == 'unknown':
        assert result['status'] == 'inconclusive' and not result['full_feasibility_established']
        for acknowledge in (False, True):
            with pytest.raises(Problem) as error:
                activate(h, policy, job['id'], acknowledge=acknowledge)
            assert error.value.code == 'RULE_CHECK_UNRESOLVED'
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Policy, policy['id']).status == 'proposed'
        return
    assert result['status'] == 'feasible' and result['full_feasibility_established']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[])['workspace']
    with pytest.raises(Problem) as error:
        activate(h, policy, job['id'], acknowledge=True)
    assert error.value.code == 'RULE_CHECK_REQUIRED'
    job, _ = checked(w)
    assert activate(h, policy, job['id'])['records'][0]['status'] == 'active'
