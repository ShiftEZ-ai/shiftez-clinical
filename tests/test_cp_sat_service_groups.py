"""Run the established pooled staffing scenarios through CP-SAT as well."""
import copy
import json
from collections import Counter
from datetime import timedelta
import pytest
from packages.contracts.schemas import TypeDefinition
from packages.domain import cp_sat
from packages.domain.cp_sat import generate
from packages.domain.rule_catalogue_migration import who_where
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from .golden_checks import place
from .scheduler_departments import apply
from . import test_service_group_rules as cases
from .test_rule_catalogue_guard import catalogue, line
from .test_schedule_score_scale import department


@pytest.fixture
def cp_cases(monkeypatch):
    monkeypatch.setattr(cases, 'generate', lambda data: generate(
        {**data, 'generation_options': {'mode': 'fill_gaps'}}, time_budget_seconds=10))
    return cases


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_pooled_clinics(cp_cases, request, database):
    cp_cases.test_pooled_clinic_cover_counts_people_once_and_splits_peer_absence(request, database)


@pytest.mark.parametrize('normal_alternative', [True, False])
def test_normal_places_before_overflow(cp_cases, h, normal_alternative):
    cp_cases.test_allocation_uses_normal_places_before_explicit_overflow(h, normal_alternative)


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_conditional_cover(cp_cases, request, database):
    cp_cases.test_conditional_cover_requires_other_eligible_people_and_guides_allocation(request.getfixturevalue(database))


@pytest.mark.parametrize('intervals, expected', [
    ([(8, 12), (8, 12)], 0.5),
    ([(8, 10), (8, 10), (10, 12), (10, 12)], 0.5),
    ([(8, 12), (9, 11), (9, 11)], 0.6667),
    ([(9, 11), (8, 12), (9, 11)], 0.3333),
])
def test_advisory_pooled_cover_uses_canonical_session_score_subject(h, intervals, expected):
    from copy import deepcopy
    from packages.domain.score import schedule_score
    from packages.domain.validation import evaluate

    typ = h.configure('assignment_types', {'name': 'Optional pooled places', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 1}]}})['record']['id']
    # Safety kinds are always mandatory. Compare the objective for a pooled advisory target.
    h.cover_target(2, {'service_ids': h.seed['services'][:2]}, settings={'aggregation': 'service_group'})
    workspace = h.workspace()
    for index in range(len(intervals)):
        workspace = h.shift(workspace, typ=typ, people=[], service=index % 2, location=index % 2)['workspace']
    data = h.snapshot(workspace)
    person = h.seed['people'][0]
    data['people'] = {person: data['people'][person]}
    # Order the intervals by canonical session identity, independent of generated UUIDs.
    for session, (start, end) in zip(sorted(data['shifts'], key=lambda s: s['id']), intervals):
        session['start'] = f'2026-10-04T{start:02}:00:00+02:00'
        session['end'] = f'2026-10-04T{end:02}:00:00+02:00'
    data['generation_options'] = {'mode': 'fill_gaps'}

    result = generate(data, 10, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    after = deepcopy(data)
    for addition in result['additions']:
        next(s for s in after['shifts'] if s['id'] == addition['shift_id'])['participants'].append(addition['participant'])
    canonical = schedule_score(after, evaluate(after), data['generation_options'])['components']['rules']['value']
    assert canonical == expected
    assert result['objective_components']['rules']['value'] == canonical
    assert result['compiled_component_values']['rules'] == pytest.approx(canonical, abs=0.000051)


def _pooled_receipt_fixture():
    data = department()
    people = list(data['people'])[:3]
    data['people'] = {pid: data['people'][pid] for pid in people}
    data['memberships'] = [row for row in data['memberships'] if row['person_id'] in data['people']]
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] in data['people']]
    data['availability'] = []
    template = copy.deepcopy(data['shifts'][0])
    template['participants'] = []
    template['start'], template['end'] = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    template['locked'] = False
    template['type_snapshot']['definition']['requirements'] = []
    data['types'][template['assignment_type_id']]['definition']['requirements'] = []
    services = list(data['services'])[:2]
    data['shifts'] = [
        {**copy.deepcopy(template), 'id': 'pooled-a', 'service_ids': [services[0]]},
        {**copy.deepcopy(template), 'id': 'pooled-b', 'service_ids': [services[1]]},
    ]
    data['focus_ids'] = ['pooled-a', 'pooled-b']
    data['generation_session_ids'] = ['pooled-a', 'pooled-b']
    data['policies'] = [{
        'id': 'pooled-policy', 'revision': 1, 'name': 'Pooled receipt fixture', 'kind': 'minimum_cover',
        'status': 'active', 'active': True, 'department_id': data['workspace']['department_id'],
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': {'rule': {'kind': 'minimum_cover', 'minimum': 2, 'aggregation': 'service_group'},
                       'scope': {'service_ids': services}, 'severity': 'mandatory',
                       'exception_allowed': False},
    }]
    data['generation_options'] = {'mode': 'fill_gaps'}
    data['fingerprint'] = 'pooled-fixture-v1'
    return data


def _catalogue_cover(data, *lines):
    [policy] = data['policies']
    _, where = who_where(policy['definition']['scope'])
    cover = catalogue('people_per_session', *({'where': where, **row} for row in lines),
                      settings={'minimum_cover': {'aggregation': 'service_group'}})
    data['policies'] = [{**policy, 'kind': 'catalogue', 'definition': cover['definition']}]


def _cover_gaps(data):
    return sorted((f['severity'], f['detail']['required'], f['detail']['available'])
                  for f in finding_observations(evaluate(data)) if f['code'] == 'SCOPED_COVERAGE_GAP')


def _greedy_pooled_cover_fixture():
    data = _pooled_receipt_fixture()
    first, _, third = data['people']
    numbers = {'min': {'value': 1, 'level': 'mandatory'}}
    left, right = [line(numbers=numbers, who={
        'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [pid]}]})
        for pid in (first, third)]
    right.update(_source_identity=left['id'], _source_index=0)
    _catalogue_cover(data, left, right)
    data['planning_population'] = {'pooled-a': [first], 'pooled-b': [third]}
    assert _cover_gaps(data) == [('error', 1, 0), ('error', 1, 0)]
    return data, {first, third}


def test_pooled_cover_compiles_minimum_and_target_from_one_line():
    from packages.domain.score import schedule_score

    data = _pooled_receipt_fixture()
    _catalogue_cover(data, line(numbers={'min': {'value': 2, 'level': 'mandatory'},
                                        'target': {'value': 3, 'level': 'medium'}}))
    first, second, _ = data['people']
    data['planning_population'] = {'pooled-a': [first], 'pooled-b': [second]}

    short = copy.deepcopy(data)
    place(short, 'pooled-a', [first])
    assert ('error', 2, 1) in _cover_gaps(short)
    short['planning_population']['pooled-b'] = []
    probe = generate(short, 5, deterministic=True, feasibility_only=True)
    assert probe['solver_status'] == 'INFEASIBLE', probe

    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    candidate = apply(data, result)
    validation = evaluate(candidate)
    assert validation['valid'], validation
    assert _cover_gaps(candidate) == [('warning', 3, 2)]
    canonical = schedule_score(candidate, validation, data['generation_options'])['components']['rules']['value']
    assert canonical < 1
    assert result['compiled_component_values']['rules'] == pytest.approx(canonical, abs=0.000051)
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert coverage['value'] == 0 and coverage['proven_optimal'], coverage


@pytest.mark.parametrize('shared_source', [False, True], ids=['approved-lines', 'projected-pieces'])
def test_pooled_cover_keeps_the_stricter_person_scope(shared_source):
    data = _pooled_receipt_fixture()
    first, second, third = data['people']
    broad = line(numbers={'min': {'value': 2, 'level': 'mandatory'}})
    narrow = line(numbers={'min': {'value': 2, 'level': 'mandatory'}},
                  who={'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [first, second]}]})
    if shared_source:
        # Projected variants of an approved line retain that line's public provenance.
        narrow.update(_source_identity=broad['id'], _source_index=0)
    _catalogue_cover(data, broad, narrow)
    data['planning_population'] = {'pooled-a': [first], 'pooled-b': [second, third]}

    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    candidate = apply(data, result)
    assert evaluate(candidate)['valid']
    assert {row['participant']['person_id'] for row in result['additions']} >= {first, second}

    short = copy.deepcopy(data)
    place(short, 'pooled-a', [first])
    place(short, 'pooled-b', [third])
    assert _cover_gaps(short) == [('error', 2, 1)]
    data['planning_population']['pooled-b'] = [third]
    probe = generate(data, 5, deterministic=True, feasibility_only=True)
    assert probe['solver_status'] == 'INFEASIBLE', probe


def test_pooled_cover_distinct_floor_proofs_survive_checkpoint_rebuild_and_restore(monkeypatch):
    from apps.worker.main import RESUME_CHECKPOINT_FIELDS
    from packages.domain import solver_resume
    from .test_solver_search_budget import store_checkpoints

    data = _pooled_receipt_fixture()
    services = list(data['services'])[:3]
    assignments = dict(zip(('pooled-a', 'pooled-b', 'pooled-c'), data['people']))
    data['shifts'].append({**copy.deepcopy(data['shifts'][0]), 'id': 'pooled-c', 'service_ids': [services[2]]})
    start = aware(data['shifts'][0]['start'])
    end = start + timedelta(hours=1)
    for shift in data['shifts']:
        shift['end'] = end.isoformat()
    data['focus_ids'] = data['generation_session_ids'] = list(assignments)
    data['planning_population'] = {sid: [pid] for sid, pid in assignments.items()}
    lines = [line(where=who_where({'service_ids': services[:size]})[1],
                  numbers={'min': {'value': size + 1, 'level': 'mandatory'}}) for size in (2, 3)]
    _catalogue_cover(data, *lines)

    legacy_states, replacements = [], []

    def save_replacement(state):
        if 'model' in state:
            assert state['checkpoint_assignments'] == legacy_states[0]['checkpoint_assignments']
            assert not state['has_solution'] and not state['hint']
            replacements.append(solver_resume.compress_state(state))

    # Use the same preparation format and compiler to reproduce the old cover payload and key.
    with monkeypatch.context() as legacy:
        legacy.setattr(solver_resume, '_PREPARATION_SEMANTICS', {})
        legacy.setattr(solver_resume, 'SEMANTIC_PREPARATION_KEYS', solver_resume.SEMANTIC_PREPARATION_KEYS -
                       {'_advisory_catalogue_slot', '_scoped_cover_key'})
        fresh = generate(data, 5, deterministic=True, diagnostic_proposal=True,
                         checkpoint=store_checkpoints(legacy_states))
    [old] = legacy_states
    assert old['checkpoint_assignments'] == [[sid, pid] for sid, pid in assignments.items()]
    legacy_state = solver_resume.compress_state({key: value for key, value in old.items()
                                                 if key not in RESUME_CHECKPOINT_FIELDS})
    legacy_state['checkpoint'] = {key: value for key, value in old.items() if key in RESUME_CHECKPOINT_FIELDS}
    rebuilt = generate(data, 5, deterministic=True, diagnostic_proposal=True,
                       resume_state=legacy_state, checkpoint=save_replacement)
    [state] = replacements
    assert not rebuilt['preparation_reused'] and state['key'] != legacy_state['key']

    resumed = generate(data, 5, deterministic=True, diagnostic_proposal=True, resume_state=state)
    assert resumed['preparation_reused'], resumed
    for result in (fresh, rebuilt, resumed):
        assert result['status'] == 'candidate_with_gaps' and not result['validation']['valid'], result
        assert {row['shift_id']: row['participant']['person_id'] for row in result['additions']} == assignments
        assert not result['removals']
        gaps = [row for row in finding_observations(result['validation']) if row['code'] == 'SCOPED_COVERAGE_GAP']
        assert {(row['shift_id'], row['rule_id'], row['start'], row['end'], row['severity']) for row in gaps} == {
            ('pooled-a', 'pooled-policy', start.isoformat(), end.isoformat(), 'error')}
        assert sorted((row['detail']['line'], row['detail']['required'], row['detail']['available'])
                      for row in gaps) == [(0, 3, 2), (1, 4, 3)]
        coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
        assert coverage['value'] == (2 + 3) * 60 and coverage['proven_optimal'], coverage
        assert not coverage.get('solver_inconsistency')
        public = json.dumps(result['validation'])
        assert all(key not in public for key in ('_scoped_cover_key', '_scoped_cover_policy', '_advisory_catalogue_slot'))


@pytest.mark.parametrize('path', ['confirmed', 'interrupted_rebuild', 'interrupted_restore'])
def test_reconstructed_checkpoint_preserves_aliased_fixed_bookings(monkeypatch, path):
    from ortools.sat.python import cp_model
    from packages.domain import solver_resume
    from packages.domain.solver_control import SolverControl
    from .test_solver_search_budget import store_checkpoints

    data = _pooled_receipt_fixture()
    first, second, _ = data['people']
    place(data, 'pooled-a', [first])
    place(data, 'pooled-b', [second])
    data['policies'] = []
    data['generation_session_ids'] = ['pooled-a']
    selected_pairs = [['pooled-a', first]]
    old = {'key': 'old-preparation', 'checkpoint_assignments': selected_pairs,
           'has_solution': True, 'hint': [1]}
    updates = {}
    saved = []
    store = store_checkpoints(saved)

    def interrupted_after_preparation(state):
        store(state)
        raise SystemExit('Worker lost after preparing the replacement')

    if path == 'interrupted_restore':
        with pytest.raises(SystemExit, match='preparing the replacement'):
            generate(data, 5, deterministic=True, resume_state=old, checkpoint=interrupted_after_preparation)
        assert saved[0]['has_solution'] is False and saved[0]['hint'] == []
        old = solver_resume.compress_state(saved[0])

    original_solve = SolverControl._solve_once
    completed = []

    def complete(control, solver, model, tier, *, extend_slice=True):
        assert tier is None
        prepared = solver_resume.restore(saved[0], saved[0]['key'])
        fixed_a = prepared['choices']['pooled-a', first].index
        fixed_b = prepared['choices']['pooled-b', second].index
        assert fixed_a == fixed_b
        assert list(model.proto.variables[fixed_a].domain) == [1, 1]
        assert [str(row) for row in model.proto.constraints] == [
            str(row) for row in prepared['model'].proto.constraints]
        completed.append(fixed_a)
        status = (original_solve(control, solver, model, tier, extend_slice=extend_slice)
                  if path == 'confirmed' else cp_model.UNKNOWN)
        updates['stop'] = True
        control.poll()
        return status

    monkeypatch.setattr(SolverControl, '_solve_once', complete)
    result = generate(data, 5, deterministic=True, resume_state=old, checkpoint=store,
                      search_control=lambda: updates)
    [fixed] = completed
    assert result['preparation_reused'] is (path == 'interrupted_restore')
    assert result['additions'] == result['removals'] == []
    assert saved[0]['checkpoint_assignments'] == selected_pairs
    if path == 'confirmed':
        assert result['status'] == 'candidate_feasible' and result['validation']['valid']
        assert result['search_stop']['reason'] == 'operator_stop'
        assert not result['optimality_proven']
        assert saved[0]['has_solution'] and saved[0]['hint'][fixed] == 1
        # A serialized value outside the original domain cannot broaden the completion model.
        inconsistent = copy.deepcopy(saved[0])
        inconsistent['hint'][fixed] = 0
        rejected = generate(data, 5, deterministic=True, resume_state=inconsistent, checkpoint=store)
        assert rejected['status'] == 'translation_error' and not rejected.get('optimality_proven')
        assert completed == [fixed]
    else:
        assert result['status'] == 'needs_more_time' and result['solver_status'] == 'UNKNOWN'
        assert not result.get('optimality_proven') and result['generation_outcome']['candidate'] == 'none'
        assert saved[0]['has_solution'] is False and saved[0]['hint'] == []
        assert 'result' not in saved[0]


def test_rebuilt_assignment_timeout_searches_the_full_model(monkeypatch):
    from packages.domain.solver_control import SolverControl

    data = _pooled_receipt_fixture()
    original = copy.deepcopy(data)
    first = next(iter(data['people']))
    old = {'key': 'old-preparation', 'checkpoint_assignments': [['pooled-a', first]]}
    solve = SolverControl.solve
    attempts = []

    def timeout_rebuild(control, solver, model, tier):
        attempts.append(tier)
        if tier is None:
            assert not control.stopped
            control.completion_budget = control.completion_spent = 1
            control.last_solve_deterministic_time = 0
            return cp_sat.cp_model.UNKNOWN
        if tier == 'repair':
            control.last_solve_deterministic_time = 0
            return cp_sat.cp_model.UNKNOWN
        assert not control.checkpoint_provisional
        return solve(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', timeout_rebuild)
    result = generate(data, 5, deterministic=True, resume_state=old, _recovering_checkpoint=True)

    assert attempts[0] is None and attempts.count(None) == 1 and 0 in attempts and len(attempts) > 2
    assert not result['preparation_reused']
    assert result['status'] == 'candidate_feasible' and result['solver_status'] == 'OPTIMAL'
    assert evaluate(apply(data, result))['valid']
    assert data == original


def test_greedy_pooled_cover_fills_the_scope_that_reports_the_gap():
    from packages.domain.generation import generate as generate_greedy

    data, expected_people = _greedy_pooled_cover_fixture()

    result = generate_greedy(data, 5)
    assert result['status'] == 'candidate_feasible', result
    assert evaluate(apply(data, result))['valid']
    assert {row['participant']['person_id'] for row in result['additions']} == expected_people


def test_greedy_pooled_cover_fills_the_scope_that_reports_the_gap_without_hook(monkeypatch):
    from packages.domain import generation

    data, _ = _greedy_pooled_cover_fixture()
    recheck_init = generation.Recheck.__init__

    def without_hook(self, data, **_):
        recheck_init(self, data)

    monkeypatch.setattr(generation.Recheck, '__init__', without_hook)
    original = copy.deepcopy(data)
    with pytest.raises(RuntimeError, match='Greedy scheduling requires the scoped cover gap hook'):
        generation.generate(data, 5)
    assert data == original


def test_pooled_cover_fixed_seed_keeps_solver_receipt():
    data = _pooled_receipt_fixture()

    models = []
    compiled = generate(copy.deepcopy(data), 5, workers=1, deterministic=True, feasibility_only=True,
                        _on_model=models.append)
    assert compiled['status'] == 'model_ready'
    assert (len(models[0].proto.variables), len(models[0].proto.constraints)) == (9, 7)
    result = generate(copy.deepcopy(data), 5, workers=1, deterministic=True)
    repeated = generate(copy.deepcopy(data), 5, workers=1, deterministic=True)
    assert result['status'] == repeated['status'] == 'candidate_feasible'
    assert result['solver_status'] == repeated['solver_status'] == 'OPTIMAL'
    assert result['weighted_status'] == repeated['weighted_status'] == 'OPTIMAL'
    assert result['optimality_proven'] and repeated['optimality_proven']
    objectives = [(row['name'], row['value'], row['proven_optimal']) for row in result['objectives']]
    additions = [(row['shift_id'], row['participant']['person_id']) for row in result['additions']]
    assert objectives == [('coverage', 0, True), ('weighted', 2, True)]
    assert additions == [
        ('pooled-b', '70a7e206-3c3b-5007-bb9c-2f7f5a81f2dd'),
        ('pooled-b', 'd197e3f0-3530-5256-80eb-1e332a82c2aa'),
    ]
    assert objectives == [(row['name'], row['value'], row['proven_optimal']) for row in repeated['objectives']]
    assert additions == [(row['shift_id'], row['participant']['person_id']) for row in repeated['additions']]
    assert result['removals'] == repeated['removals']
    assert result['generation_outcome'] == {
        'status': 'OPTIMAL', 'candidate': 'valid', 'strict_status': None, 'optimality_proven': True,
    }
    assert result['generation_outcome'] == repeated['generation_outcome']
    assert {key: result.get(key) for key in ('generation_outcome', 'generation_scope', 'planning_population')} == \
        {key: repeated.get(key) for key in ('generation_outcome', 'generation_scope', 'planning_population')}


def _as_cover_target(policy):
    # Safety kinds are always mandatory. A catalogue target preserves advisory coverage pressure.
    definition = policy['definition']
    who, where = who_where(definition['scope'])
    rule = definition['rule']
    settings = {key: value for key, value in rule.items() if key not in ('kind', 'minimum')}
    target = catalogue('people_per_session', line(who=who, where=where,
        numbers={'target': {'value': rule['minimum'], 'level': 'medium'}}, settings={'minimum_cover': settings}))
    return {**policy, 'kind': 'catalogue', 'definition': target['definition']}


def _pooled_objective_fixture(severity, *, ordered_fill=False, triggered=False):
    data = _pooled_receipt_fixture()
    services = list(data['services'])[:3]
    template = copy.deepcopy(data['shifts'][0])
    template['participants'] = []
    template['locked'] = False
    shifts = [
        {**copy.deepcopy(template), 'id': 'pooled-a', 'service_ids': [services[0]]},
        {**copy.deepcopy(template), 'id': 'pooled-b', 'service_ids': [services[1]]},
        {**copy.deepcopy(template), 'id': 'pooled-c', 'service_ids': [services[0]]},
        {**copy.deepcopy(template), 'id': 'target', 'service_ids': [services[2]]},
    ]
    shifts[-1]['type_snapshot']['definition']['requirements'] = TypeDefinition(
        requirements=[{'minimum': 0, 'target': 1, 'maximum': 1}]).model_dump(mode='json')['requirements']
    data['shifts'] = shifts
    data['focus_ids'] = [shift['id'] for shift in shifts]
    data['generation_session_ids'] = list(data['focus_ids'])
    policy = copy.deepcopy(data['policies'][0])
    policy['definition']['rule']['minimum'] = 4
    if triggered:
        policy['definition']['rule']['when_person_ids'] = [next(iter(data['people']))]
    data['policies'] = [policy if severity == 'mandatory' else _as_cover_target(policy)]
    people = list(data['people'])
    data['planning_population'] = {shift['id']: [people[index % 3]] for index, shift in enumerate(shifts)}
    data['planning_population']['target'] = [people[2]]
    if severity == 'advisory' or ordered_fill:
        preference = copy.deepcopy(policy)
        preference.update(id='fill-priority', name='Configured fill priority', kind='allocation_preference')
        preference['definition'] = {
            'rule': {'kind': 'allocation_preference', 'priority': 0, 'session_priority': 5},
            'scope': {}, 'severity': 'advisory',
        }
        data['policies'].append(preference)
        data['generation_options']['allocation_order'] = 'tiered'
    data['fingerprint'] = 'pooled-objective-' + severity
    return data


# One worker, deterministic seed 1, three pooled anchors competing with a target.
# The advisory receipt keeps the exact fill loss while the weighted score excludes the order ranks.
@pytest.mark.parametrize('severity,diagnostic,expected', [
    ('mandatory', True, {
        'status': 'candidate_with_gaps', 'solver_status': 'OPTIMAL', 'weighted_status': 'OPTIMAL',
        'objectives': [('coverage', 720), ('desired_coverage', 240), ('weighted', 70000003)],
        'additions': ['pooled-a', 'pooled-b', 'pooled-c'],
    }),
    ('advisory', False, {
        'status': 'candidate_feasible', 'solver_status': 'OPTIMAL', 'weighted_status': 'OPTIMAL',
        'objectives': [('coverage', 0), ('desired_coverage', 0), ('fill:desired:5', 1500), ('weighted', 234721988)],
        'additions': ['pooled-a', 'pooled-b', 'target'],
    }),
], ids=['mandatory-diagnostic', 'advisory'])
def test_pooled_cover_replays_objective_terms_across_anchor_cells(severity, diagnostic, expected, record_property):
    data = _pooled_objective_fixture(severity)
    result = generate(data, 5, workers=1, deterministic=True,
                      diagnostic_proposal=diagnostic)
    receipt = {
        **{key: result[key] for key in ('status', 'solver_status', 'weighted_status', 'generation_outcome')},
        'objectives': [(row['name'], row['value'], row['proven_optimal']) for row in result['objectives']],
        'assignments': [(row['shift_id'], row['participant']['person_id']) for row in result['additions']],
        'removals': result['removals'],
    }
    record_property('pooled_receipt', json.dumps(receipt, sort_keys=True, separators=(',', ':')))
    assert all(row['proven_optimal'] for row in result['objectives'])
    assert not result['removals']
    assert {key: result[key] for key in ('status', 'solver_status', 'weighted_status')} == {
        key: expected[key] for key in ('status', 'solver_status', 'weighted_status')}
    assert [(row['name'], row['value']) for row in result['objectives']] == expected['objectives']
    assert [(row['shift_id'], row['participant']['person_id']) for row in result['additions']] == [
        (sid, data['planning_population'][sid][0]) for sid in expected['additions']]


def _selected_pooled_objective_fixture(*, competing_mandatory=False, pooled_a_minimum=None):
    data = _pooled_objective_fixture('mandatory')
    data['generation_session_ids'] = ['pooled-a', 'pooled-b', 'target']
    data['planning_population']['target'] = data['planning_population']['pooled-b']
    context = next(shift for shift in data['shifts'] if shift['id'] == 'pooled-c')
    context['participants'] = [{
        'id': 'context-c', 'shift_id': 'pooled-c',
        'person_id': data['planning_population']['pooled-c'][0],
        'start': context['start'], 'end': context['end'], 'participation': 'staff',
        'overtime': False, 'revision': 1, 'team_lead': False,
    }]
    for sid, minimum, hard in [('pooled-a', pooled_a_minimum or 1, pooled_a_minimum is not None),
                               ('target', 4 if competing_mandatory else 2, competing_mandatory)]:
        policy = copy.deepcopy(data['policies'][0])
        policy.update(id=sid + '-policy', name=sid + ' single scoped minimum')
        policy['definition']['rule'] = {'kind': 'minimum_cover', 'minimum': minimum}
        service = next(shift['service_ids'][0] for shift in data['shifts'] if shift['id'] == sid)
        policy['definition']['scope'] = {'service_ids': [service]}
        data['policies'].append(policy if hard else _as_cover_target(policy))
    return data


def test_pooled_cover_with_unselected_session_keeps_solver_validator_units_aligned(record_property):
    data = _selected_pooled_objective_fixture(competing_mandatory=True)
    result = generate(data, 5, workers=1, deterministic=True, diagnostic_proposal=True)
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    additions = [(row['shift_id'], row['participant']['person_id']) for row in result['additions']]
    assert additions == [
        ('pooled-a', data['planning_population']['pooled-a'][0]),
        ('pooled-b', data['planning_population']['pooled-b'][0]),
    ], result
    after = copy.deepcopy(data)
    for row in result['additions']:
        next(shift for shift in after['shifts'] if shift['id'] == row['shift_id'])['participants'].append(row['participant'])
    validation = evaluate(after)
    gap_order = [(finding['shift_id'], finding['start'], finding['detail']['required'] - finding['detail']['available'])
                 for finding in finding_observations(validation)
                 if finding.get('code') == 'SCOPED_COVERAGE_GAP']
    assert gap_order == [('pooled-a', '2026-10-04T06:00:00+00:00', 1),
                         ('target', '2026-10-04T06:00:00+00:00', 4)]
    floor_rows = [{'shift_id': 'pooled-a', 'code': 'SCOPED_COVERAGE_GAP',
                   'start': '2026-10-04T06:00:00+00:00', 'end': '2026-10-04T10:00:00+00:00',
                   'rule_id': 'pooled-policy', 'weight': 2},
                  {'shift_id': 'target', 'code': 'SCOPED_COVERAGE_GAP',
                   'start': '2026-10-04T06:00:00+00:00', 'end': '2026-10-04T10:00:00+00:00',
                   'rule_id': 'target-policy', 'weight': 1}]
    validator_total = cp_sat._required_coverage_deficit({**validation, '_coverage_floor_rows': floor_rows})
    record_property('f2_diag', json.dumps({
        'coverage': coverage, 'validator_total': validator_total, 'additions': additions,
        'gap_order': gap_order, 'warnings': result.get('warnings', []),
    }, sort_keys=True))
    assert coverage['value'] == validator_total == 6 * 240
    assert coverage['value'] > 0
    assert not coverage.get('solver_inconsistency', False), result
    assert not any('Solver inconsistency' in warning for warning in result.get('warnings', [])), result


def test_pooled_cover_anchors_on_lowest_selected_peer_when_context_is_lowest():
    data = _selected_pooled_objective_fixture()
    context = next(shift for shift in data['shifts'] if shift['id'] == 'pooled-c')
    context['id'] = 'pooled-0'
    data['planning_population']['pooled-0'] = data['planning_population'].pop('pooled-c')
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    context['participants'][0]['shift_id'] = 'pooled-0'
    result = generate(data, 5, workers=1, deterministic=True, diagnostic_proposal=True)
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert coverage['value'] == 2 * 240, result
    assert [(row['shift_id'], row['participant']['person_id']) for row in result['additions']] == [
        ('pooled-a', data['planning_population']['pooled-a'][0]),
        ('pooled-b', data['planning_population']['pooled-b'][0]),
    ]
    assert not coverage.get('solver_inconsistency', False), result
    assert not any('Solver inconsistency' in warning for warning in result.get('warnings', [])), result


def test_pooled_cover_floor_rows_are_keyed_per_cell():
    validation = {
        '_coverage_floor_rows': [
            {'shift_id': 'anchor', 'code': 'SCOPED_COVERAGE_GAP',
             'start': aware('2026-10-04T05:00:00+00:00'), 'end': aware('2026-10-04T09:00:00+00:00'),
             'rule_id': 'pooled-policy', 'weight': 2},
            {'shift_id': 'anchor', 'code': 'SCOPED_COVERAGE_GAP',
             'start': aware('2026-10-04T09:00:00+00:00'), 'end': aware('2026-10-04T13:00:00+00:00'),
             'rule_id': 'pooled-policy', 'weight': 1},
        ],
        'findings': [
            {'code': 'SCOPED_COVERAGE_GAP', 'shift_id': 'anchor',
             'start': '2026-10-04T05:00:00+00:00', 'end': '2026-10-04T09:00:00+00:00',
             'rule_id': 'pooled-policy', 'detail': {'required': 4, 'available': 2}},
            {'code': 'SCOPED_COVERAGE_GAP', 'shift_id': 'anchor',
             'start': '2026-10-04T09:00:00+00:00', 'end': '2026-10-04T13:00:00+00:00',
             'rule_id': 'pooled-policy', 'detail': {'required': 2, 'available': 1}},
        ],
    }
    assert cp_sat._required_coverage_deficit(validation) == 5 * 240


def test_pooled_cover_and_later_single_cell_keep_distinct_floor_weights(record_property):
    data = _selected_pooled_objective_fixture(pooled_a_minimum=2)
    data['generation_session_ids'] = ['pooled-a', 'pooled-b', 'pooled-c', 'target']
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    context = next(shift for shift in data['shifts'] if shift['id'] == 'pooled-c')
    context['start'] = '2026-10-04T10:00:00+02:00'
    context['participants'][0]['start'] = context['start']
    result = generate(data, 5, workers=1, deterministic=True, diagnostic_proposal=True)
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    gaps = [(finding['shift_id'], finding['start'], finding['end'], finding['rule_id'],
             finding['detail']['required'] - finding['detail']['available'])
            for finding in finding_observations(result['validation'])
            if finding['code'] == 'SCOPED_COVERAGE_GAP']
    record_property('per_cell_diag', json.dumps({'coverage': coverage, 'gaps': gaps,
                                               'warnings': result.get('warnings', [])}, sort_keys=True))
    assert len({(start, end) for sid, start, end, _, _ in gaps if sid == 'pooled-a'}) == 2
    assert any(rule_id == 'pooled-policy' for _, _, _, rule_id, _ in gaps)
    assert any(rule_id == 'pooled-a-policy' for _, _, _, rule_id, _ in gaps)
    assert not coverage.get('solver_inconsistency', False), result
    assert not any('Solver inconsistency' in warning for warning in result.get('warnings', [])), result


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
@pytest.mark.parametrize('triggered', [False, True], ids=['always', 'triggered'])
def test_pooled_cover_replay_reuses_deficit_and_fill_variables(severity, triggered, monkeypatch, record_property):
    from packages.domain.cp_sat_score import ScoreModel

    data = _pooled_objective_fixture(severity, ordered_fill=True, triggered=triggered)
    data.pop('planning_population')
    positive, deficit_flags, models = ScoreModel.positive, [], []

    def count_deficit_flags(self, expression):
        if getattr(expression, 'name', None) == 'preference_deficit':
            deficit_flags.append(expression.index)
        return positive(self, expression)

    def capture(model, tiers):
        names = Counter(variable.name for variable in model.proto.variables)
        assert names['distinct_person'] == 3 - int(triggered)  # Trigger people do not supply staffing credit.
        assert names['preference_deficit'] == 1
        assert names['fill_stage_cost'] == 2
        fill = next(terms for name, terms, _ in tiers
                    if name in {'fill:5', 'fill:mandatory_cover:5', 'fill:desired:5'})
        assert sorted(Counter(term.index for term in fill).values()) == ([3] if severity == 'mandatory' else [1, 3])
        models.append((len(model.proto.variables), len(model.proto.constraints)))

    monkeypatch.setattr(ScoreModel, 'positive', count_deficit_flags)
    result = generate(data, 5, workers=1, deterministic=True,
                      diagnostic_proposal=severity == 'mandatory', _on_objectives=capture)
    assert result['status'] == 'model_ready'
    assert result['solver_status'] == result['weighted_status'] == 'UNKNOWN'
    assert len(deficit_flags) == (1 if severity == 'advisory' else 0)
    assert len(models) == 1
    record_property('model_variables_constraints', json.dumps(models[0]))
